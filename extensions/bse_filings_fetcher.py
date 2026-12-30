"""Automated official BSE Reg 30 Concall Transcript & Presentation PDF fetcher.

Filters high-signal Reg 30 announcements, enforces strict download guards (15s timeout,
20 MB max, `%PDF-` magic header, 1s polite delay, SHA-256 skip), saves into
`data/concalls/`, and immediately runs `concall_ingest.py` into `concall_documents`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import psycopg
import requests

from extensions.concall_ingest import (
    DEFAULT_CONCALL_DIR,
    DEFAULT_DB_DSN,
    parse_concall_pdf,
    upsert_concall_record,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIP_MAP_PATH = REPO_ROOT / "data" / "bse_scrip_map.json"
BSE_PDF_BASE = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"
MAX_PDF_BYTES = 20 * 1024 * 1024  # 20 MB
HTTP_TIMEOUT_SEC = 15
POLITE_DELAY_SEC = 1.0

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bseindia.com/",
}

SKIP_KEYWORDS = (
    "trading window",
    "closure of trading window",
    "newspaper",
    "loss of share certificate",
    "duplicate share",
    "intimation of board meeting",
    "postal ballot",
    "agm",
    "annual general meeting",
)


def classify_bse_announcement(headline: str, subcat: str = "") -> Optional[str]:
    """Return 'CONCALL', 'PRESENTATION', 'ORDER_WIN', or None if low-signal clerical noise."""
    text = f"{headline} {subcat}".lower()
    if any(sk in text for sk in SKIP_KEYWORDS):
        return None
    if any(k in text for k in ("transcript", "earnings call", "concall", "conference call")):
        return "CONCALL"
    if any(k in text for k in ("investor presentation", "presentation", "analyst meet")):
        return "PRESENTATION"
    if any(k in text for k in ("order win", "contract", "award of order", "press release")):
        return "ORDER_WIN"
    return None


def _load_scrip_map() -> dict[str, str]:
    if SCRIP_MAP_PATH.exists():
        try:
            data = json.loads(SCRIP_MAP_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k).upper(): str(v) for k, v in data.items()}
        except Exception:
            pass
    return {}


def _save_scrip_map(smap: dict[str, str]) -> None:
    try:
        SCRIP_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
        SCRIP_MAP_PATH.write_text(json.dumps(smap, indent=2), encoding="utf-8")
    except Exception:
        pass


def resolve_bse_scrip_code(symbol: str, bse_client: Any) -> Optional[str]:
    sym = symbol.strip().upper()
    smap = _load_scrip_map()
    if sym in smap:
        return smap[sym]
    try:
        code = bse_client.getScripCode(sym)
        if code:
            smap[sym] = str(code)
            _save_scrip_map(smap)
            return str(code)
    except Exception:
        return None
    return None


def download_and_validate_pdf(
    url: str,
    dest_path: Path,
    *,
    http_get: Any = None,
) -> Optional[bytes]:
    """Download PDF with 15s timeout, 20 MB cap, and `%PDF-` magic header guard."""
    getter = http_get or requests.get
    try:
        resp = getter(url, headers=HEADERS, timeout=HTTP_TIMEOUT_SEC, stream=True)
        if getattr(resp, "status_code", 0) != 200:
            return None
        content = bytearray()
        if hasattr(resp, "iter_content"):
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                content.extend(chunk)
                if len(content) > MAX_PDF_BYTES:
                    return None
        else:
            raw = getattr(resp, "content", b"")
            if len(raw) > MAX_PDF_BYTES:
                return None
            content.extend(raw)
        data = bytes(content)
        if not data.startswith(b"%PDF-"):
            return None
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(data)
        return data
    except Exception:
        return None


def _existing_sha256s(db_dsn: str) -> set[str]:
    try:
        with psycopg.connect(db_dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT sha256 FROM concall_documents")
                return {str(r[0]) for r in cur.fetchall()}
    except Exception:
        return set()


def _safe_date_tag(raw_dt: str) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", raw_dt or "")
    if m:
        return m.group(1)
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def fetch_bse_company_pdfs(
    symbol: str,
    *,
    max_pdfs: int = 3,
    days_back: int = 180,
    concall_dir: Optional[Path] = None,
    db_dsn: Optional[str] = None,
    bse_client: Any = None,
    http_get: Any = None,
    sleep_sec: float = POLITE_DELAY_SEC,
) -> dict[str, Any]:
    """Fetch high-signal BSE Reg 30 PDFs & immediately ingest into concall_documents."""
    sym = symbol.strip().upper()
    cdir = concall_dir or DEFAULT_CONCALL_DIR
    cdir.mkdir(parents=True, exist_ok=True)
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    owns_client = False
    client = bse_client
    try:
        if client is None:
            from bse import BSE

            client = BSE(download_folder=str(cdir))
            owns_client = True
    except Exception as exc:
        return {"symbol": sym, "status": "BSE_UNAVAILABLE", "ingested": 0, "error": str(exc)}

    try:
        scrip_code = resolve_bse_scrip_code(sym, client)
        if not scrip_code:
            return {"symbol": sym, "status": "SCRIP_NOT_FOUND", "ingested": 0}

        to_dt = datetime.now(timezone.utc)
        from_dt = to_dt - timedelta(days=days_back)
        try:
            resp = client.announcements(
                scripcode=scrip_code,
                from_date=from_dt,
                to_date=to_dt,
                segment="equity",
            )
            rows = resp.get("Table", []) if isinstance(resp, dict) else []
        except Exception as exc:
            return {"symbol": sym, "status": "FETCH_ERROR", "ingested": 0, "error": str(exc)}

        known_hashes = _existing_sha256s(dsn)
        ingested = 0
        downloaded = 0

        for row in rows:
            if downloaded >= max_pdfs:
                break
            headline = str(row.get("HEADLINE") or row.get("NEWSSUB") or "")
            subcat = str(row.get("SUBCATNAME") or "")
            doc_kind = classify_bse_announcement(headline, subcat)
            if doc_kind is None:
                continue
            attach = str(row.get("ATTACHMENTNAME") or "").strip()
            if not attach or not attach.lower().endswith(".pdf"):
                continue

            url = f"{BSE_PDF_BASE}{attach}"
            dt_tag = _safe_date_tag(str(row.get("NEWS_DT") or row.get("DT_TM") or ""))
            dest = cdir / f"{sym}_{dt_tag}_{doc_kind}.pdf"
            if dest.exists():
                existing_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
                if existing_hash in known_hashes:
                    continue

            if downloaded > 0 and sleep_sec > 0:
                time.sleep(sleep_sec)

            data = download_and_validate_pdf(url, dest, http_get=http_get)
            if data is None:
                continue
            downloaded += 1

            sha = hashlib.sha256(data).hexdigest()
            if sha in known_hashes:
                continue

            try:
                rec = parse_concall_pdf(dest)
                with psycopg.connect(dsn, connect_timeout=3) as conn:
                    inserted = upsert_concall_record(conn, rec)
                    conn.commit()
                if inserted:
                    ingested += 1
                    known_hashes.add(sha)
            except Exception:
                continue

        return {
            "symbol": sym,
            "status": "OK",
            "scrip_code": scrip_code,
            "downloaded": downloaded,
            "ingested": ingested,
        }
    finally:
        if owns_client and hasattr(client, "exit"):
            try:
                client.exit()
            except Exception:
                pass
