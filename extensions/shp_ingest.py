"""Offline NSE SEBI Reg 31 Shareholding Pattern (SHP) XBRL parser & smart-money flags.

Strictly Decimal arithmetic, bitemporal (`filing_available_at`), zero live NSE scraping.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import psycopg

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
DEFAULT_SHP_DIR = Path(__file__).resolve().parent.parent / "data" / "shp"
FOUR_DP = Decimal("0.0001")
TWO_DP = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

# Thresholds in percentage points (100 bps = 1.00 pct pt, 200 bps = 2.00 pct pt)
PLEDGE_JUMP_RED_PP = Decimal("2.00")
PROMOTER_DROP_RED_PP = Decimal("-1.00")
INST_ACCUM_GREEN_PP = Decimal("1.00")
DILUTION_THRESHOLD_PCT = Decimal("1.00")

UPSERT_SHP_SQL = """
INSERT INTO shareholding_patterns (
    symbol,
    period_end,
    filing_available_at,
    promoter_pct,
    promoter_pledge_pct,
    fii_fpi_pct,
    dii_mf_pct,
    retail_pct,
    total_shares,
    raw_hash,
    ingested_at
)
VALUES (
    %(symbol)s,
    %(period_end)s,
    %(filing_available_at)s,
    %(promoter_pct)s,
    %(promoter_pledge_pct)s,
    %(fii_fpi_pct)s,
    %(dii_mf_pct)s,
    %(retail_pct)s,
    %(total_shares)s,
    %(raw_hash)s,
    NOW()
)
ON CONFLICT (symbol, period_end) DO UPDATE SET
    filing_available_at = EXCLUDED.filing_available_at,
    promoter_pct = EXCLUDED.promoter_pct,
    promoter_pledge_pct = EXCLUDED.promoter_pledge_pct,
    fii_fpi_pct = EXCLUDED.fii_fpi_pct,
    dii_mf_pct = EXCLUDED.dii_mf_pct,
    retail_pct = EXCLUDED.retail_pct,
    total_shares = EXCLUDED.total_shares,
    raw_hash = EXCLUDED.raw_hash,
    ingested_at = NOW();
"""


@dataclass(frozen=True)
class ShpRecord:
    symbol: str
    period_end: date
    filing_available_at: datetime
    promoter_pct: Optional[Decimal]
    promoter_pledge_pct: Optional[Decimal]
    fii_fpi_pct: Optional[Decimal]
    dii_mf_pct: Optional[Decimal]
    retail_pct: Optional[Decimal]
    total_shares: Optional[int]
    raw_hash: str


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _to_dec(raw: Any, quant: Decimal = FOUR_DP) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dec = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(quant, rounding=ROUND_HALF_UP)


def _to_int(raw: Any) -> Optional[int]:
    dec = _to_dec(raw, Decimal("1"))
    return int(dec) if dec is not None else None


def extract_symbol_from_filename(path: Path) -> str:
    prefix = path.stem.strip().split("_", 1)[0].strip()
    if not prefix:
        raise ValueError(f"Cannot extract symbol from SHP filename: {path.name}")
    return prefix.upper()


def parse_shp_xml(
    xml_text: str,
    *,
    symbol: str,
    filing_available_at: Optional[datetime] = None,
) -> ShpRecord:
    """Parse an offline NSE SEBI Reg 31 Shareholding Pattern XML into ShpRecord."""
    sym = symbol.strip().upper()
    raw_hash = hashlib.sha256(xml_text.encode("utf-8")).hexdigest()
    root = ET.fromstring(xml_text)

    facts: dict[str, str] = {}
    period_end: Optional[date] = None

    for elem in root.iter():
        ltag = _local_tag(elem.tag)
        txt = (elem.text or "").strip()
        if ltag in ("endDate", "instant") and txt and period_end is None:
            try:
                period_end = date.fromisoformat(txt[:10])
            except ValueError:
                pass
        if ltag == "DateOfReport" and txt and period_end is None:
            try:
                period_end = date.fromisoformat(txt[:10])
            except ValueError:
                pass
        if txt and ltag not in facts:
            facts[ltag] = txt

    if period_end is None:
        raise ValueError(f"Missing period_end / DateOfReport in SHP XML for {sym}")

    # Reg 31 filing statutory lag fallback: period_end + 21 days
    if filing_available_at is None:
        est = period_end + timedelta(days=21)
        filing_available_at = datetime(est.year, est.month, est.day, tzinfo=timezone.utc)

    def _pick(*keys: str) -> Optional[str]:
        for k in keys:
            if k in facts:
                return facts[k]
        return None

    promoter_pct = _to_dec(
        _pick(
            "PromoterAndPromoterGroupPercentage",
            "ShareholdingOfPromoterAndPromoterGroupPct",
            "PromoterPct",
        )
    )
    pledge_pct = _to_dec(
        _pick(
            "PercentageOfSharesPledgedOrOtherwiseEncumbered",
            "PromoterPledgePct",
            "EncumberedSharesPercentage",
        )
    )
    # Sum FPI Cat I + II if split tags exist; else read combined tag
    fpi_1 = _to_dec(_pick("ForeignPortfolioInvestorsCategoryIPct", "FpiCatIPct"))
    fpi_2 = _to_dec(_pick("ForeignPortfolioInvestorsCategoryIIPct", "FpiCatIIPct"))
    if fpi_1 is not None or fpi_2 is not None:
        fii_fpi_pct = ((fpi_1 or ZERO) + (fpi_2 or ZERO)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
    else:
        fii_fpi_pct = _to_dec(
            _pick(
                "ForeignPortfolioInvestorsPercentage",
                "ForeignInstitutionalInvestorsPercentage",
                "FiiFpiPct",
            )
        )

    dii_mf_pct = _to_dec(
        _pick(
            "DomesticInstitutionsPercentage",
            "MutualFundsPercentage",
            "DiiMfPct",
        )
    )
    retail_pct = _to_dec(
        _pick(
            "PublicShareholdingPercentage",
            "NonInstitutionsPercentage",
            "RetailPct",
        )
    )
    total_shares = _to_int(
        _pick(
            "TotalNumberOfShares",
            "TotalShares",
            "NumberOfSharesHeldInDematerializedForm",
        )
    )

    return ShpRecord(
        symbol=sym,
        period_end=period_end,
        filing_available_at=filing_available_at,
        promoter_pct=promoter_pct,
        promoter_pledge_pct=pledge_pct,
        fii_fpi_pct=fii_fpi_pct,
        dii_mf_pct=dii_mf_pct,
        retail_pct=retail_pct,
        total_shares=total_shares,
        raw_hash=raw_hash,
    )


def upsert_shp_record(conn: psycopg.Connection[Any], record: ShpRecord) -> None:
    with conn.cursor() as cur:
        cur.execute(
            UPSERT_SHP_SQL,
            {
                "symbol": record.symbol,
                "period_end": record.period_end,
                "filing_available_at": record.filing_available_at,
                "promoter_pct": record.promoter_pct,
                "promoter_pledge_pct": record.promoter_pledge_pct,
                "fii_fpi_pct": record.fii_fpi_pct,
                "dii_mf_pct": record.dii_mf_pct,
                "retail_pct": record.retail_pct,
                "total_shares": record.total_shares,
                "raw_hash": record.raw_hash,
            },
        )


def ingest_shp_directory(
    shp_dir: Path = DEFAULT_SHP_DIR,
    db_dsn: Optional[str] = None,
) -> list[dict[str, Any]]:
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    xml_files = sorted(shp_dir.glob("*.xml")) if shp_dir.exists() else []
    if not xml_files:
        return []
    results: list[dict[str, Any]] = []
    with psycopg.connect(dsn) as conn:
        for path in xml_files:
            sym = extract_symbol_from_filename(path)
            rec = parse_shp_xml(path.read_text(encoding="utf-8"), symbol=sym)
            upsert_shp_record(conn, rec)
            conn.commit()
            results.append(
                {
                    "symbol": rec.symbol,
                    "period_end": rec.period_end.isoformat(),
                    "status": "OK",
                }
            )
    return results


def evaluate_smart_money_flag(
    *,
    promoter_qoq_pp: Optional[Decimal],
    pledge_pct: Optional[Decimal],
    prev_pledge_pct: Optional[Decimal],
    pledge_qoq_pp: Optional[Decimal],
    fii_qoq_pp: Optional[Decimal],
    dii_qoq_pp: Optional[Decimal],
    dilution_detected: bool,
) -> tuple[str, str]:
    """Deterministically assign RED / GREEN / YELLOW smart-money grade and reason."""
    # RED 1: New promoter pledge introduced or pledge jumped > 200 bps QoQ
    new_pledge = (
        pledge_pct is not None
        and pledge_pct > ZERO
        and (prev_pledge_pct is None or prev_pledge_pct <= ZERO)
    )
    if new_pledge:
        return ("RED", f"New promoter pledge detected ({pledge_pct}% of promoter holding).")
    if pledge_qoq_pp is not None and pledge_qoq_pp > PLEDGE_JUMP_RED_PP:
        return ("RED", f"Promoter pledge jumped +{pledge_qoq_pp} pp QoQ (>200 bps alert).")

    # RED 2: Promoter stake drop > 100 bps QoQ without dilution/split
    if (
        promoter_qoq_pp is not None
        and promoter_qoq_pp < PROMOTER_DROP_RED_PP
        and not dilution_detected
    ):
        return (
            "RED",
            f"Promoter stake dropped {promoter_qoq_pp} pp QoQ without equity dilution.",
        )

    # GREEN: Combined FII + DII accumulation >= +100 bps QoQ with zero/falling pledge
    inst_delta: Optional[Decimal] = None
    if fii_qoq_pp is not None or dii_qoq_pp is not None:
        inst_delta = (fii_qoq_pp or ZERO) + (dii_qoq_pp or ZERO)
    pledge_safe = (
        pledge_pct is None
        or pledge_pct <= ZERO
        or (pledge_qoq_pp is not None and pledge_qoq_pp <= ZERO)
    )
    if inst_delta is not None and inst_delta >= INST_ACCUM_GREEN_PP and pledge_safe:
        return (
            "GREEN",
            f"Combined FII+DII accumulated +{inst_delta} pp QoQ with safe pledge profile.",
        )

    if dilution_detected:
        return ("YELLOW", "Share-count change detected (possible dilution/split); monitor stake.")
    return ("YELLOW", "Ownership broadly flat QoQ; no acute smart-money warning.")


def get_shp_signal(symbol: str, *, db_dsn: Optional[str] = None) -> dict[str, Any]:
    """Query latest SHP + QoQ/YoY deltas using PostgreSQL LAG() window functions."""
    sym = symbol.strip().upper()
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    sql = """
        WITH lagged AS (
            SELECT
                period_end,
                filing_available_at,
                promoter_pct,
                promoter_pledge_pct,
                fii_fpi_pct,
                dii_mf_pct,
                retail_pct,
                total_shares,
                LAG(promoter_pct, 1) OVER (ORDER BY period_end ASC) AS prev_promoter_pct,
                LAG(promoter_pledge_pct, 1) OVER (ORDER BY period_end ASC) AS prev_pledge_pct,
                LAG(fii_fpi_pct, 1) OVER (ORDER BY period_end ASC) AS prev_fii_pct,
                LAG(dii_mf_pct, 1) OVER (ORDER BY period_end ASC) AS prev_dii_pct,
                LAG(total_shares, 1) OVER (ORDER BY period_end ASC) AS prev_total_shares,
                LAG(promoter_pct, 4) OVER (ORDER BY period_end ASC) AS yoy_promoter_pct,
                LAG(fii_fpi_pct, 4) OVER (ORDER BY period_end ASC) AS yoy_fii_pct,
                LAG(dii_mf_pct, 4) OVER (ORDER BY period_end ASC) AS yoy_dii_pct
            FROM shareholding_patterns
            WHERE symbol = %s
        )
        SELECT *
        FROM lagged
        ORDER BY period_end DESC
        LIMIT 1
    """
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (sym,))
                row = cur.fetchone()
    except Exception:
        row = None

    if row is None:
        return {
            "symbol": sym,
            "status": "NO_SHP_DATA",
            "grade": "NO_DATA",
            "reason": "No SEBI Reg 31 shareholding XMLs loaded yet.",
            "period_end": None,
            "filing_available_at": None,
            "promoter_pct": None,
            "promoter_pledge_pct": None,
            "fii_fpi_pct": None,
            "dii_mf_pct": None,
            "retail_pct": None,
            "total_shares": None,
            "dilution_detected": False,
            "qoq_deltas_pp": {},
            "yoy_deltas_pp": {},
        }

    (
        p_end,
        filing_avail,
        prom,
        pledge,
        fii,
        dii,
        retail,
        shares,
        prev_prom,
        prev_pledge,
        prev_fii,
        prev_dii,
        prev_shares,
        yoy_prom,
        yoy_fii,
        yoy_dii,
    ) = row

    def _diff(cur_v: Optional[Decimal], old_v: Optional[Decimal]) -> Optional[Decimal]:
        if cur_v is None or old_v is None:
            return None
        return (cur_v - old_v).quantize(TWO_DP, rounding=ROUND_HALF_UP)

    prom_qoq = _diff(prom, prev_prom)
    pledge_qoq = _diff(pledge, prev_pledge)
    fii_qoq = _diff(fii, prev_fii)
    dii_qoq = _diff(dii, prev_dii)

    dilution = False
    if shares is not None and prev_shares is not None and prev_shares > 0:
        chg_pct = abs(
            (Decimal(shares - prev_shares) / Decimal(prev_shares)) * HUNDRED
        )
        dilution = chg_pct >= DILUTION_THRESHOLD_PCT

    grade, reason = evaluate_smart_money_flag(
        promoter_qoq_pp=prom_qoq,
        pledge_pct=pledge,
        prev_pledge_pct=prev_pledge,
        pledge_qoq_pp=pledge_qoq,
        fii_qoq_pp=fii_qoq,
        dii_qoq_pp=dii_qoq,
        dilution_detected=dilution,
    )

    return {
        "symbol": sym,
        "status": "OK",
        "grade": grade,
        "reason": reason,
        "period_end": p_end.isoformat() if isinstance(p_end, date) else str(p_end),
        "filing_available_at": (
            filing_avail.isoformat() if isinstance(filing_avail, datetime) else None
        ),
        "promoter_pct": str(prom) if prom is not None else None,
        "promoter_pledge_pct": str(pledge) if pledge is not None else None,
        "fii_fpi_pct": str(fii) if fii is not None else None,
        "dii_mf_pct": str(dii) if dii is not None else None,
        "retail_pct": str(retail) if retail is not None else None,
        "total_shares": int(shares) if shares is not None else None,
        "dilution_detected": dilution,
        "qoq_deltas_pp": {
            "promoter_pp": str(prom_qoq) if prom_qoq is not None else None,
            "pledge_pp": str(pledge_qoq) if pledge_qoq is not None else None,
            "fii_fpi_pp": str(fii_qoq) if fii_qoq is not None else None,
            "dii_mf_pp": str(dii_qoq) if dii_qoq is not None else None,
        },
        "yoy_deltas_pp": {
            "promoter_pp": (
                str(_diff(prom, yoy_prom)) if _diff(prom, yoy_prom) is not None else None
            ),
            "fii_fpi_pp": str(_diff(fii, yoy_fii)) if _diff(fii, yoy_fii) is not None else None,
            "dii_mf_pp": str(_diff(dii, yoy_dii)) if _diff(dii, yoy_dii) is not None else None,
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Offline SEBI Reg 31 SHP XML ingestor.")
    parser.add_argument("--dir", type=Path, default=DEFAULT_SHP_DIR)
    args = parser.parse_args(argv)
    rows = ingest_shp_directory(args.dir)
    if not rows:
        print(f"No .xml files found in {args.dir}")
        return 0
    for r in rows:
        print(f"symbol={r['symbol']} | period_end={r['period_end']} | status={r['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
