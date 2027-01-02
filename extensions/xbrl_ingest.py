"""Offline NSE XBRL filing ingestor for quarterly_financials.

Parses local .xml files from data/xbrl/ (default) using ONLY offline
FilingResult.from_xbrl(...) and upserts rows into PostgreSQL.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import psycopg
from nse_xbrl import FilingResult
from psycopg.types.json import Jsonb

DEFAULT_DATABASE_URL = (
    "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
)

MONEY_QUANT = Decimal("0.01")
RATIO_QUANT = Decimal("0.0001")

UPSERT_SQL = """
INSERT INTO quarterly_financials (
    symbol,
    period_end,
    is_consolidated,
    revenue,
    pat,
    ebitda,
    total_assets,
    debt_equity_ratio,
    raw_facts,
    source_file,
    filing_available_at,
    ingested_at
)
VALUES (
    %(symbol)s,
    %(period_end)s,
    %(is_consolidated)s,
    %(revenue)s,
    %(pat)s,
    %(ebitda)s,
    %(total_assets)s,
    %(debt_equity_ratio)s,
    %(raw_facts)s,
    %(source_file)s,
    %(filing_available_at)s,
    NOW()
)
ON CONFLICT (symbol, period_end, is_consolidated) DO UPDATE SET
    revenue = EXCLUDED.revenue,
    pat = EXCLUDED.pat,
    ebitda = EXCLUDED.ebitda,
    total_assets = EXCLUDED.total_assets,
    debt_equity_ratio = EXCLUDED.debt_equity_ratio,
    raw_facts = EXCLUDED.raw_facts,
    source_file = EXCLUDED.source_file,
    filing_available_at = EXCLUDED.filing_available_at,
    ingested_at = NOW();
"""


@dataclass(frozen=True)
class FinancialRecord:
    symbol: str
    period_end: date
    is_consolidated: bool
    revenue: Optional[Decimal]
    pat: Optional[Decimal]
    ebitda: Optional[Decimal]
    total_assets: Optional[Decimal]
    debt_equity_ratio: Optional[Decimal]
    raw_facts: dict[str, Any]
    source_file: str
    filing_available_at: Optional[datetime] = None


def extract_symbol_from_filename(path: Path) -> str:
    """Extract uppercased ticker symbol from filename prefix before '_'."""
    stem = path.stem.strip()
    if not stem:
        raise ValueError(f"Empty filename stem for path: {path}")
    prefix = stem.split("_", 1)[0].strip()
    if not prefix:
        raise ValueError(f"Cannot extract symbol from filename: {path.name}")
    return prefix.upper()


def to_decimal(value: Any, quant: Decimal) -> Optional[Decimal]:
    """Convert numeric values to Decimal without binary float rounding drift."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(quant, rounding=ROUND_HALF_UP)


def _extract_raw_fact(raw_facts: dict[str, Any], key: str) -> Any:
    """Extract scalar value from nse_xbrl raw_facts (handles {'OneD': val} nesting)."""
    val = raw_facts.get(key)
    if isinstance(val, dict):
        if "OneD" in val:
            return val["OneD"]
        return next(iter(val.values()), None)
    return val


def parse_xbrl_file(path: Path, *, is_consolidated: bool = True) -> FinancialRecord:
    """Parse a local XBRL XML file offline into a FinancialRecord."""
    symbol = extract_symbol_from_filename(path)
    xml_text = path.read_text(encoding="utf-8")

    result = FilingResult.from_xbrl(
        xml_text,
        symbol=symbol,
        is_consolidated=is_consolidated,
    )
    if result.period_end is None:
        raise ValueError(f"Missing period_end (OneD endDate) in {path.name}")

    raw_facts = dict(result.raw_facts or {})
    filing_available_at: Optional[datetime] = None
    # Fallback to period_end + 45 days (NSE statutory lag) when no disclosure date exists
    raw_facts["filing_date_estimated"] = True
    est_date = result.period_end + timedelta(days=45)
    filing_available_at = datetime(est_date.year, est_date.month, est_date.day, tzinfo=timezone.utc)

    # Support NSE Banking taxonomy tags cleanly when Ind AS tags are absent.
    # Banks report InterestEarned / TotalIncome instead of RevenueFromOperations
    # and do not report industrial EBITDA (ebitda stays NULL).
    rev_val = result.q_revenue
    pat_val = result.q_pat
    ebitda_val = result.q_ebitda
    if rev_val is None:
        for bank_key in ("InterestEarned", "TotalIncome"):
            cand = _extract_raw_fact(raw_facts, bank_key)
            if cand is not None:
                rev_val = cand
                raw_facts["taxonomy"] = "BANKING"
                break
    if pat_val is None:
        for pat_key in ("NetProfitLossForPeriod", "ProfitLossForPeriod", "ProfitLossForThePeriod"):
            cand = _extract_raw_fact(raw_facts, pat_key)
            if cand is not None:
                pat_val = cand
                break

    return FinancialRecord(
        symbol=symbol,
        period_end=result.period_end,
        is_consolidated=is_consolidated,
        revenue=to_decimal(rev_val, MONEY_QUANT),
        pat=to_decimal(pat_val, MONEY_QUANT),
        ebitda=to_decimal(ebitda_val, MONEY_QUANT),
        total_assets=to_decimal(result.bs_total_assets, MONEY_QUANT),
        debt_equity_ratio=to_decimal(result.debt_equity_ratio, RATIO_QUANT),
        raw_facts=raw_facts,
        source_file=path.name,
        filing_available_at=filing_available_at,
    )


def upsert_record(conn: psycopg.Connection[Any], record: FinancialRecord) -> None:
    """Upsert a single FinancialRecord into quarterly_financials."""
    params = {
        "symbol": record.symbol,
        "period_end": record.period_end,
        "is_consolidated": record.is_consolidated,
        "revenue": record.revenue,
        "pat": record.pat,
        "ebitda": record.ebitda,
        "total_assets": record.total_assets,
        "debt_equity_ratio": record.debt_equity_ratio,
        "raw_facts": Jsonb(record.raw_facts),
        "source_file": record.source_file,
        "filing_available_at": record.filing_available_at,
    }
    with conn.cursor() as cur:
        cur.execute(UPSERT_SQL, params)


def format_summary_line(
    symbol: str,
    period_end: Optional[date],
    revenue: Optional[Decimal],
    pat: Optional[Decimal],
    status: str,
) -> str:
    period_str = period_end.isoformat() if period_end is not None else "N/A"
    rev_str = str(revenue) if revenue is not None else "None"
    pat_str = str(pat) if pat is not None else "None"
    return (
        f"symbol={symbol} | period_end={period_str} | "
        f"revenue={rev_str} | pat={pat_str} | status={status}"
    )


def ingest_directory(
    xbrl_dir: Path,
    database_url: str,
) -> list[dict[str, Any]]:
    """Parse and upsert all *.xml files in xbrl_dir, returning per-file summaries."""
    xml_files = sorted(xbrl_dir.glob("*.xml"))
    if not xml_files:
        print(f"No .xml files found in {xbrl_dir}")
        return []

    summaries: list[dict[str, Any]] = []
    with psycopg.connect(database_url) as conn:
        for xml_path in xml_files:
            symbol = "UNKNOWN"
            try:
                symbol = extract_symbol_from_filename(xml_path)
                record = parse_xbrl_file(xml_path, is_consolidated=True)
                upsert_record(conn, record)
                conn.commit()
                status = "OK"
                line = format_summary_line(
                    record.symbol,
                    record.period_end,
                    record.revenue,
                    record.pat,
                    status,
                )
                print(line)
                summaries.append(
                    {
                        "file": xml_path.name,
                        "symbol": record.symbol,
                        "period_end": record.period_end,
                        "revenue": record.revenue,
                        "pat": record.pat,
                        "ebitda": record.ebitda,
                        "total_assets": record.total_assets,
                        "debt_equity_ratio": record.debt_equity_ratio,
                        "status": status,
                    }
                )
            except Exception as exc:
                conn.rollback()
                status = f"ERROR: {exc}"
                print(format_summary_line(symbol, None, None, None, status))
                summaries.append(
                    {
                        "file": xml_path.name,
                        "symbol": symbol,
                        "period_end": None,
                        "revenue": None,
                        "pat": None,
                        "status": status,
                    }
                )
    return summaries


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline NSE XBRL ingestor for quarterly_financials."
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=Path("data/xbrl"),
        help="Directory containing local XBRL .xml files (default: data/xbrl)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    database_url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)

    if not args.dir.exists() or not args.dir.is_dir():
        print(f"Directory does not exist: {args.dir}", file=sys.stderr)
        return 1

    summaries = ingest_directory(args.dir, database_url)
    has_errors = any(not item["status"].startswith("OK") for item in summaries)
    return 1 if has_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
