"""Two-stage catalyst discovery and fetch worker for catalyst_events.

Stage 1 (Zero-Browser Discovery):
    Parse configured RSS feeds with feedparser, match title + summary
    case-insensitively against WATCHLIST symbols and aliases, and deduplicate
    URLs already in PostgreSQL before launching Chromium.

Stage 2 (Targeted Crawl4AI Fetch):
    - URLs ending in .pdf skip Chromium and persist summary metadata.
    - Article URLs are fetched via AsyncWebCrawler with stealth + pruning filter.
    - Block-page hygiene guard discards failed, 403/429, short (<80 chars), or
      anti-bot-marker responses.

Stage 3 (Persist):
    Insert valid items into catalyst_events using ON CONFLICT (url) DO NOTHING.
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import feedparser
import psycopg
import requests
from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig
from crawl4ai.content_filter_strategy import PruningContentFilterLXML
from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator
from dateutil import parser as date_parser

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5432/market_intel"
DEFAULT_WATCHLIST = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK"]

RSS_FEEDS: dict[str, str] = {
    "nse_announcements": "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
    "livemint_companies": "https://www.livemint.com/rss/companies",
    "livemint_industry": "https://www.livemint.com/rss/industry",
}

SYMBOL_ALIASES: dict[str, list[str]] = {
    "RELIANCE": ["Reliance Industries", "RIL"],
    "TCS": ["Tata Consultancy", "Tata Consultancy Services"],
    "INFY": ["Infosys"],
    "HDFCBANK": ["HDFC Bank"],
    "ICICIBANK": ["ICICI Bank"],
}

ANTI_BOT_MARKERS: tuple[str, ...] = (
    "Just a moment",
    "Attention Required",
    "Access Denied",
    "Enable JavaScript and cookies",
    "cf-browser-verification",
)

MAX_BODY_CHARS = 8000
MIN_MARKDOWN_CHARS = 80

RSS_TIMEOUT_SECONDS = 15
RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
}

INSERT_SQL = """
INSERT INTO catalyst_events (
    symbol,
    source,
    title,
    url,
    published_at,
    fetched_at,
    body_markdown
)
VALUES (
    %(symbol)s,
    %(source)s,
    %(title)s,
    %(url)s,
    %(published_at)s,
    %(fetched_at)s,
    %(body_markdown)s
)
ON CONFLICT (url) DO NOTHING;
"""


@dataclass(frozen=True)
class CandidateEvent:
    symbol: str
    source: str
    title: str
    url: str
    summary: str
    published_at: Optional[datetime]


@dataclass(frozen=True)
class CatalystRow:
    symbol: str
    source: str
    title: str
    url: str
    published_at: Optional[datetime]
    fetched_at: datetime
    body_markdown: str


@dataclass
class RunStats:
    rss_scanned: int = 0
    watchlist_matches: int = 0
    skipped_existing: int = 0
    fetched_ok: int = 0
    rejected_blocked_or_empty: int = 0
    rows_inserted: int = 0


def build_symbol_patterns(watchlist: list[str]) -> list[tuple[str, list[re.Pattern[str]]]]:
    """Build case-insensitive regex patterns for each symbol and its aliases."""
    compiled: list[tuple[str, list[re.Pattern[str]]]] = []
    for raw_sym in watchlist:
        sym = raw_sym.strip().upper()
        if not sym:
            continue
        terms = [sym] + SYMBOL_ALIASES.get(sym, [])
        patterns = [
            re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
            for term in terms
        ]
        compiled.append((sym, patterns))
    return compiled


def match_symbol(
    text: str, symbol_patterns: list[tuple[str, list[re.Pattern[str]]]]
) -> Optional[str]:
    for sym, patterns in symbol_patterns:
        if any(pat.search(text) for pat in patterns):
            return sym
    return None


def parse_published_at(entry: Any) -> Optional[datetime]:
    """Parse feed entry publish timestamp into UTC datetime, or None."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed is not None:
        try:
            ts = calendar.timegm(parsed)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            pass

    raw = entry.get("published") or entry.get("updated")
    if raw:
        try:
            dt = date_parser.parse(str(raw))
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def is_pdf_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(".pdf")


def fetch_existing_urls(db_dsn: str, urls: list[str]) -> set[str]:
    if not urls:
        return set()
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT url FROM catalyst_events WHERE url = ANY(%s)",
                (urls,),
            )
            return {row[0] for row in cur.fetchall()}


def discover_candidates(
    watchlist: list[str],
    db_dsn: str,
    stats: RunStats,
) -> list[CandidateEvent]:
    """Stage 1: Parse RSS feeds, match watchlist, and dedupe existing DB URLs."""
    symbol_patterns = build_symbol_patterns(watchlist)
    matched: list[CandidateEvent] = []
    seen_urls: set[str] = set()

    for source, feed_url in RSS_FEEDS.items():
        try:
            resp = requests.get(
                feed_url,
                headers=RSS_HEADERS,
                timeout=RSS_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as exc:
            print(f"[WARN] Failed to fetch/parse feed {source} ({feed_url}): {exc}")
            continue

        entries = getattr(feed, "entries", []) or []
        for entry in entries:
            stats.rss_scanned += 1
            title = str(entry.get("title") or "").strip()
            summary = str(entry.get("summary") or entry.get("description") or "").strip()
            url = str(entry.get("link") or "").strip()
            if not url:
                continue

            haystack = f"{title} {summary}"
            sym = match_symbol(haystack, symbol_patterns)
            if sym is None:
                continue

            stats.watchlist_matches += 1
            if url in seen_urls:
                stats.skipped_existing += 1
                continue
            seen_urls.add(url)

            matched.append(
                CandidateEvent(
                    symbol=sym,
                    source=source,
                    title=title or url,
                    url=url,
                    summary=summary,
                    published_at=parse_published_at(entry),
                )
            )

    existing = fetch_existing_urls(db_dsn, [c.url for c in matched])
    fresh: list[CandidateEvent] = []
    for candidate in matched:
        if candidate.url in existing:
            stats.skipped_existing += 1
        else:
            fresh.append(candidate)
    return fresh


def extract_markdown(result: Any) -> str:
    md = getattr(result, "markdown", None)
    if md is None:
        return ""
    if isinstance(md, str):
        return md.strip()
    fit = getattr(md, "fit_markdown", None)
    if isinstance(fit, str) and fit.strip():
        return fit.strip()
    raw = getattr(md, "raw_markdown", None)
    if isinstance(raw, str):
        return raw.strip()
    return str(md).strip()


def is_rejected_result(result: Any, markdown_text: str) -> Optional[str]:
    """Return rejection reason string if result fails hygiene guard, else None."""
    if not getattr(result, "success", False):
        return f"crawl failed ({getattr(result, 'error_message', 'unknown error')})"

    status_code = getattr(result, "status_code", None)
    if status_code in (403, 429):
        return f"HTTP {status_code}"

    if len(markdown_text) < MIN_MARKDOWN_CHARS:
        return f"markdown too short ({len(markdown_text)} chars)"

    lowered = markdown_text.lower()
    for marker in ANTI_BOT_MARKERS:
        if marker.lower() in lowered:
            return f"anti-bot marker ({marker!r})"

    return None


async def fetch_candidates(
    candidates: list[CandidateEvent],
    stats: RunStats,
) -> list[CatalystRow]:
    """Stage 2: Skip Chromium for PDFs; fetch articles via Crawl4AI with guards."""
    rows: list[CatalystRow] = []
    article_candidates: list[CandidateEvent] = []

    for candidate in candidates:
        if is_pdf_url(candidate.url):
            parts = [f"Official PDF filing linked: {candidate.title}"]
            if candidate.summary:
                parts.append(candidate.summary)
            body = "\n\n".join(parts)[:MAX_BODY_CHARS]
            rows.append(
                CatalystRow(
                    symbol=candidate.symbol,
                    source=candidate.source,
                    title=candidate.title,
                    url=candidate.url,
                    published_at=candidate.published_at,
                    fetched_at=datetime.now(timezone.utc),
                    body_markdown=body,
                )
            )
            stats.fetched_ok += 1
        else:
            article_candidates.append(candidate)

    if not article_candidates:
        return rows

    browser_config = BrowserConfig(
        headless=True,
        enable_stealth=True,
        verbose=False,
    )
    run_config = CrawlerRunConfig(
        wait_until="load",
        delay_before_return_html=1.5,
        max_retries=2,
        markdown_generator=DefaultMarkdownGenerator(
            content_filter=PruningContentFilterLXML(
                threshold=0.48,
                threshold_type="dynamic",
                min_word_threshold=15,
            )
        ),
    )

    async with AsyncWebCrawler(config=browser_config) as crawler:
        for candidate in article_candidates:
            md_text = ""
            reason: Optional[str] = None
            try:
                res = await crawler.arun(url=candidate.url, config=run_config)
                md_text = extract_markdown(res)
                reason = is_rejected_result(res, md_text)
            except Exception as exc:
                reason = f"exception: {exc}"

            if reason is not None:
                fallback_md = _scrapling_article_fallback(candidate.url)
                if fallback_md:
                    rows.append(
                        CatalystRow(
                            symbol=candidate.symbol,
                            source=candidate.source,
                            title=candidate.title,
                            url=candidate.url,
                            published_at=candidate.published_at,
                            fetched_at=datetime.now(timezone.utc),
                            body_markdown=fallback_md[:MAX_BODY_CHARS],
                        )
                    )
                    stats.fetched_ok += 1
                    continue
                stats.rejected_blocked_or_empty += 1
                print(f"[REJECT] {candidate.symbol} | {candidate.url} | {reason}")
                continue

            rows.append(
                CatalystRow(
                    symbol=candidate.symbol,
                    source=candidate.source,
                    title=candidate.title,
                    url=candidate.url,
                    published_at=candidate.published_at,
                    fetched_at=datetime.now(timezone.utc),
                    body_markdown=md_text[:MAX_BODY_CHARS],
                )
            )
            stats.fetched_ok += 1

    return rows


def _scrapling_article_fallback(url: str) -> str:
    """Fallback via Scrapling (Tier A -> Tier B) when Crawl4AI hits a block page."""
    try:
        from extensions.scrapling_client import fetch_fast, fetch_stealth_html, is_block_page
    except Exception:
        return ""
    html = fetch_fast(url, timeout_sec=15)
    if not html or is_block_page(html):
        html = fetch_stealth_html(url, timeout_ms=25000)
    if not html or is_block_page(html):
        return ""
    # Strip tags minimally without adding dependencies
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < MIN_MARKDOWN_CHARS:
        return ""
    return text[:MAX_BODY_CHARS]


def persist_rows(db_dsn: str, rows: list[CatalystRow], stats: RunStats) -> None:
    """Stage 3: Insert valid catalyst rows with ON CONFLICT (url) DO NOTHING."""
    if not rows:
        return
    with psycopg.connect(db_dsn) as conn:
        with conn.cursor() as cur:
            for row in rows:
                cur.execute(
                    INSERT_SQL,
                    {
                        "symbol": row.symbol,
                        "source": row.source,
                        "title": row.title,
                        "url": row.url,
                        "published_at": row.published_at,
                        "fetched_at": row.fetched_at,
                        "body_markdown": row.body_markdown[:MAX_BODY_CHARS],
                    },
                )
                if cur.rowcount == 1:
                    stats.rows_inserted += 1
        conn.commit()


def print_summary_table(stats: RunStats) -> None:
    rows = [
        ("RSS entries scanned", stats.rss_scanned),
        ("Watchlist matches", stats.watchlist_matches),
        ("Skipped existing URLs", stats.skipped_existing),
        ("Fetched OK", stats.fetched_ok),
        ("Rejected (blocked/empty)", stats.rejected_blocked_or_empty),
        ("Rows inserted into Postgres", stats.rows_inserted),
    ]
    metric_width = max(len(label) for label, _ in rows)
    count_width = max(len("Count"), max(len(str(val)) for _, val in rows))
    sep = f"+-{'-' * metric_width}-+-{'-' * count_width}-+"
    print("\nCatalyst Worker Summary")
    print(sep)
    print(f"| {'Metric'.ljust(metric_width)} | {'Count'.rjust(count_width)} |")
    print(sep)
    for label, val in rows:
        print(f"| {label.ljust(metric_width)} | {str(val).rjust(count_width)} |")
    print(sep)


def parse_symbols(raw: Optional[str]) -> list[str]:
    if not raw:
        return list(DEFAULT_WATCHLIST)
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Two-stage RSS + Crawl4AI catalyst ingestion worker."
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default=None,
        help="Comma-separated watchlist symbols (default: RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    db_dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    watchlist = parse_symbols(args.symbols)
    stats = RunStats()

    candidates = discover_candidates(watchlist, db_dsn, stats)
    rows = asyncio.run(fetch_candidates(candidates, stats))
    persist_rows(db_dsn, rows, stats)
    print_summary_table(stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
