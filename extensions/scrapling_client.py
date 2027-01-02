"""Unified deterministic, SSRF-safe Scrapling client (Tier A fast + Tier B stealth).

Tier A: `FetcherSession(impersonate="chrome")` — HTTP/3 TLS-impersonated, no Chromium.
Tier B: `StealthySession(record_requests=True)` — fallback only on 401/403/429 or
        anti-bot HTML pages, capturing XHR JSON directly via `session.network.search()`.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import time
from typing import Any, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 20 * 1024 * 1024  # 20 MB
MIN_DOMAIN_DELAY_SEC = 2.0
DEFAULT_TIMEOUT_SEC = 20

BLOCK_MARKERS = (
    "just a moment",
    "attention required",
    "access denied",
    "enable javascript and cookies",
    "cf-browser-verification",
    "akamai",
    "edgesuite",
)

_LAST_HIT_BY_HOST: dict[str, float] = {}


def is_ssrf_safe_url(url: str) -> bool:
    """Reject non-HTTP(S) schemes and loopback/private/link-local/reserved IP targets."""
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "0.0.0.0"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
        return True
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            addr = ipaddress.ip_address(info[4][0])
            if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
                return False
    except socket.gaierror:
        # DNS unresolved (offline tests/hosts): allow scheme/hostname check only if not literal IP
        return False
    return True


def is_block_page(text: str, status_code: Optional[int] = None) -> bool:
    """Detect HTTP 401/403/429 or Cloudflare/Akamai anti-bot challenge bodies."""
    if status_code in (401, 403, 429):
        return True
    if not text:
        return True
    low = text[:4000].lower()
    return any(marker in low for marker in BLOCK_MARKERS)


def _pace_domain(url: str, min_delay: float = MIN_DOMAIN_DELAY_SEC) -> None:
    host = (urlparse(url).hostname or "").lower()
    if not host or min_delay <= 0:
        return
    last = _LAST_HIT_BY_HOST.get(host, 0.0)
    wait = min_delay - (time.monotonic() - last)
    if wait > 0:
        time.sleep(wait)
    _LAST_HIT_BY_HOST[host] = time.monotonic()


def _extract_body_text(resp: Any) -> str:
    if resp is None:
        return ""
    body = getattr(resp, "body", None)
    if isinstance(body, bytes):
        if len(body) > MAX_RESPONSE_BYTES:
            return ""
        return body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        return body if len(body.encode("utf-8", errors="ignore")) <= MAX_RESPONSE_BYTES else ""
    text = getattr(resp, "text", None) or getattr(resp, "html_content", None) or ""
    if isinstance(text, str) and len(text.encode("utf-8", errors="ignore")) <= MAX_RESPONSE_BYTES:
        return text
    return ""


def fetch_fast(
    url: str,
    *,
    warmup_url: Optional[str] = None,
    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
    headers: Optional[dict[str, str]] = None,
    check_ssrf: bool = True,
) -> Optional[str]:
    """Tier-A TLS-impersonated fetch using Scrapling FetcherSession (no Chromium)."""
    if check_ssrf and not is_ssrf_safe_url(url):
        logger.warning("SSRF guard blocked URL: %s", url)
        return None
    if warmup_url and check_ssrf and not is_ssrf_safe_url(warmup_url):
        logger.warning("SSRF guard blocked warmup URL: %s", warmup_url)
        return None

    try:
        from scrapling.fetchers import FetcherSession

        with FetcherSession(impersonate="chrome") as session:
            if warmup_url:
                _pace_domain(warmup_url)
                session.get(warmup_url, stealthy_headers=True, timeout=timeout_sec)
            _pace_domain(url)
            resp = session.get(
                url,
                stealthy_headers=True,
                timeout=timeout_sec,
                headers=headers or {},
            )
            status = getattr(resp, "status", None)
            text = _extract_body_text(resp)
            if is_block_page(text, status_code=status):
                logger.warning("Tier-A fetch blocked/empty status=%s url=%s", status, url)
                return None
            return text
    except Exception as exc:
        logger.warning("Tier-A FetcherSession failed for %s: %s", url, type(exc).__name__)
        return None


def fetch_stealth_json(
    page_url: str,
    api_url_pattern: str,
    *,
    timeout_ms: int = 30000,
    check_ssrf: bool = True,
) -> Optional[Any]:
    """Tier-B StealthySession XHR capture returning parsed JSON payload or None."""
    if check_ssrf and not is_ssrf_safe_url(page_url):
        logger.warning("SSRF guard blocked stealth URL: %s", page_url)
        return None
    try:
        from scrapling.fetchers import StealthySession

        _pace_domain(page_url)
        with StealthySession(
            headless=True,
            network_idle=True,
            record_requests=True,
            solve_cloudflare=True,
            timeout=timeout_ms,
        ) as session:
            session.fetch(page_url)
            records = session.network.search(url_pattern=api_url_pattern, limit=None)
            for rec in reversed(records or []):
                body = getattr(rec, "response_body", None) or getattr(rec, "body", None)
                if not body:
                    continue
                if isinstance(body, bytes):
                    if len(body) > MAX_RESPONSE_BYTES:
                        continue
                    body = body.decode("utf-8", errors="replace")
                if isinstance(body, str):
                    try:
                        return json.loads(body)
                    except json.JSONDecodeError:
                        continue
        return None
    except Exception as exc:
        logger.warning("Tier-B StealthySession failed for %s: %s", page_url, type(exc).__name__)
        return None


def fetch_stealth_html(
    url: str,
    *,
    timeout_ms: int = 30000,
    check_ssrf: bool = True,
) -> Optional[str]:
    """Tier-B StealthySession HTML fallback when Tier A is blocked."""
    if check_ssrf and not is_ssrf_safe_url(url):
        logger.warning("SSRF guard blocked stealth HTML URL: %s", url)
        return None
    try:
        from scrapling.fetchers import StealthySession

        _pace_domain(url)
        with StealthySession(
            headless=True,
            network_idle=True,
            solve_cloudflare=True,
            timeout=timeout_ms,
        ) as session:
            page = session.fetch(url)
            text = _extract_body_text(page)
            if is_block_page(text, status_code=getattr(page, "status", None)):
                return None
            return text
    except Exception as exc:
        logger.warning("Tier-B stealth HTML failed for %s: %s", url, type(exc).__name__)
        return None
