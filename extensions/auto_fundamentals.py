"""Tier-2 automated quarterly financials backfill via yfinance with strict XBRL priority.

IRONCLAD RULE:
  NEVER overwrites any row in `quarterly_financials` where `data_source = 'EXCHANGE_XBRL'`.
  Only inserts missing `(symbol, period_end)` quarters or updates `YFINANCE_FALLBACK` rows.

Units:
  - `revenue`, `pat`, `ebitda`, `total_assets` stored in absolute INR (consistent with XBRL).
  - `operating_cash_flow`, `free_cash_flow`, `total_debt`, `total_equity` stored in INR Crores.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

import psycopg
import redis
from psycopg.types.json import Jsonb

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
CACHE_PREFIX = "skopaq:auto_fin:"
CACHE_TTL_SECONDS = 86400  # 24 hours

CRORE = Decimal("10000000")
TWO_DP = Decimal("0.01")
FOUR_DP = Decimal("0.0001")
ZERO = Decimal("0")

UPSERT_FALLBACK_SQL = """
INSERT INTO quarterly_financials (
    symbol,
    period_end,
    is_consolidated,
    revenue,
    pat,
    ebitda,
    total_assets,
    debt_equity_ratio,
    operating_cash_flow,
    free_cash_flow,
    total_debt,
    total_equity,
    data_source,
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
    %(operating_cash_flow)s,
    %(free_cash_flow)s,
    %(total_debt)s,
    %(total_equity)s,
    %(data_source)s,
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
    operating_cash_flow = EXCLUDED.operating_cash_flow,
    free_cash_flow = EXCLUDED.free_cash_flow,
    total_debt = EXCLUDED.total_debt,
    total_equity = EXCLUDED.total_equity,
    data_source = EXCLUDED.data_source,
    raw_facts = EXCLUDED.raw_facts,
    source_file = EXCLUDED.source_file,
    filing_available_at = EXCLUDED.filing_available_at,
    ingested_at = NOW()
WHERE quarterly_financials.data_source <> 'EXCHANGE_XBRL';
"""


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _q4(value: Decimal) -> Decimal:
    return value.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def _to_dec(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return dec if dec.is_finite() else None


def _to_crores(raw: Optional[Decimal]) -> Optional[Decimal]:
    if raw is None:
        return None
    return _q2(raw / CRORE)


def _pick_metric(df: Any, col: Any, keys: tuple[str, ...]) -> Optional[Decimal]:
    if df is None or getattr(df, "empty", True) or col not in df.columns:
        return None
    norm_index = {str(idx).replace(" ", "").lower(): idx for idx in df.index}
    for k in keys:
        if k in df.index:
            val = _to_dec(df.loc[k, col])
            if val is not None:
                return val
        nk = k.replace(" ", "").lower()
        if nk in norm_index:
            val = _to_dec(df.loc[norm_index[nk], col])
            if val is not None:
                return val
    return None


def _col_to_date(col: Any) -> Optional[date]:
    if isinstance(col, datetime):
        return col.date()
    if isinstance(col, date):
        return col
    try:
        return datetime.fromisoformat(str(col)[:10]).date()
    except ValueError:
        return None


def parse_yfinance_statements(
    symbol: str,
    *,
    income_df: Any,
    balance_df: Any,
    cashflow_df: Any,
    yearly_cashflow_df: Any = None,
    is_bank: bool = False,
) -> list[dict[str, Any]]:
    """Extract normalized Decimal quarterly rows from yfinance DataFrames."""
    sym = symbol.strip().upper()
    if income_df is None or getattr(income_df, "empty", True):
        return []

    cf_source = cashflow_df
    cf_is_annual = False
    if cf_source is None or getattr(cf_source, "empty", True):
        if yearly_cashflow_df is not None and not getattr(yearly_cashflow_df, "empty", True):
            cf_source = yearly_cashflow_df
            cf_is_annual = True

    records: list[dict[str, Any]] = []
    for col in income_df.columns:
        p_end = _col_to_date(col)
        if p_end is None:
            continue

        rev_keys = (
            ("Interest Income", "Total Revenue", "Operating Revenue")
            if is_bank
            else ("Total Revenue", "Operating Revenue", "Interest Income")
        )
        rev = _pick_metric(income_df, col, rev_keys)
        pat = _pick_metric(
            income_df,
            col,
            ("Net Income", "Net Income Common Stockholders", "Net Income Continuous Operations"),
        )
        if rev is None and pat is None:
            continue

        # Detect bank implicitly if Interest Income exists without EBITDA
        ebitda = None if is_bank else _pick_metric(income_df, col, ("EBITDA", "Normalized EBITDA"))

        # Find matching balance-sheet column by date
        bs_col = None
        if balance_df is not None and not getattr(balance_df, "empty", True):
            for c in balance_df.columns:
                if _col_to_date(c) == p_end:
                    bs_col = c
                    break
        total_assets = _pick_metric(balance_df, bs_col, ("Total Assets",)) if bs_col else None
        total_debt_abs = (
            _pick_metric(balance_df, bs_col, ("Total Debt", "Long Term Debt")) if bs_col else None
        )
        total_equity_abs = (
            _pick_metric(
                balance_df,
                bs_col,
                ("Stockholders Equity", "Total Equity Gross Minority Interest", "Common Stock Equity"),  # noqa: E501
            )
            if bs_col
            else None
        )
        de_ratio: Optional[Decimal] = None
        if (
            total_debt_abs is not None
            and total_equity_abs is not None
            and total_equity_abs > ZERO
        ):
            de_ratio = _q4(total_debt_abs / total_equity_abs)

        # Match cashflow column by exact date (or nearest year if annual fallback)
        cf_col = None
        if cf_source is not None and not getattr(cf_source, "empty", True):
            for c in cf_source.columns:
                c_dt = _col_to_date(c)
                if c_dt == p_end:
                    cf_col = c
                    break
            if cf_col is None and cf_is_annual:
                for c in cf_source.columns:
                    c_dt = _col_to_date(c)
                    if c_dt is not None and abs((c_dt - p_end).days) <= 95:
                        cf_col = c
                        break

        ocf_abs = (
            _pick_metric(
                cf_source,
                cf_col,
                ("Operating Cash Flow", "Cash Flow From Continuing Operating Activities"),
            )
            if cf_col
            else None
        )
        fcf_abs = _pick_metric(cf_source, cf_col, ("Free Cash Flow",)) if cf_col else None

        est_avail = p_end + timedelta(days=45)
        filing_avail = datetime(est_avail.year, est_avail.month, est_avail.day, tzinfo=timezone.utc)
        records.append(
            {
                "symbol": sym,
                "period_end": p_end,
                "is_consolidated": True,
                "revenue": _q2(rev) if rev is not None else None,
                "pat": _q2(pat) if pat is not None else None,
                "ebitda": _q2(ebitda) if ebitda is not None else None,
                "total_assets": _q2(total_assets) if total_assets is not None else None,
                "debt_equity_ratio": de_ratio,
                "operating_cash_flow": _to_crores(ocf_abs),
                "free_cash_flow": _to_crores(fcf_abs),
                "total_debt": _to_crores(total_debt_abs),
                "total_equity": _to_crores(total_equity_abs),
                "data_source": "YFINANCE_FALLBACK",
                "raw_facts": {
                    "provider": "yfinance",
                    "filing_date_estimated": True,
                    "cashflow_annual_fallback": cf_is_annual,
                    "taxonomy": "BANKING" if is_bank else "IND_AS",
                },
                "source_file": f"yfinance:{sym}.NS",
                "filing_available_at": filing_avail,
            }
        )
    return records


def upsert_fallback_records(
    conn: psycopg.Connection[Any],
    records: list[dict[str, Any]],
) -> int:
    """Upsert fallback rows WITHOUT ever overwriting EXCHANGE_XBRL rows."""
    written = 0
    with conn.cursor() as cur:
        for rec in records:
            payload = {
                **rec,
                "data_source": rec.get("data_source") or "YFINANCE_FALLBACK",
                "raw_facts": Jsonb(rec["raw_facts"]),
            }
            cur.execute(UPSERT_FALLBACK_SQL, payload)
            written += cur.rowcount
    return written


def fetch_exchange_api_quarterly_fallback(
    symbol: str,
    *,
    is_bank: bool = False,
) -> list[dict[str, Any]]:
    """Fallback via Scrapling capturing NSE public corporate financial-results XBRL XML.

    Tagged `data_source = 'EXCHANGE_API_FALLBACK'` (never overwrites `EXCHANGE_XBRL`).
    """
    import json

    from nse_xbrl import FilingResult

    from extensions.scrapling_client import fetch_fast, fetch_stealth_json
    from extensions.xbrl_ingest import _extract_raw_fact

    sym = symbol.strip().upper()
    url = (
        f"https://www.nseindia.com/api/integrated-filing-results"
        f"?index=equities&symbol={sym}"
    )
    raw = fetch_fast(url, warmup_url="https://www.nseindia.com", timeout_sec=15)
    data: Any = None
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
    if not data:
        data = fetch_stealth_json(
            f"https://www.nseindia.com/get-quotes/equity?symbol={sym}",
            "integrated-filing-results",
            timeout_ms=30000,
        )
    if not data:
        return []
    items = (
        data.get("data", [])
        if isinstance(data, dict)
        else (data if isinstance(data, list) else [])
    )

    # Pick up to 4 most recent Consolidated financial filings (fallback to Standalone if needed)
    chosen: dict[date, dict[str, Any]] = {}
    for pref in ("Consolidated", "Standalone"):
        for item in items:
            if "financ" not in str(item.get("type") or "").lower():
                continue
            cons = str(item.get("consolidated") or "").strip()
            if cons.lower() != pref.lower():
                continue
            xbrl_url = str(item.get("xbrl") or "").strip()
            if not xbrl_url.startswith("http"):
                continue
            raw_end = str(item.get("qe_Date") or item.get("toDate") or "").strip()
            p_end: Optional[date] = None
            for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d"):
                try:
                    p_end = datetime.strptime(raw_end[:11], fmt).date()
                    break
                except ValueError:
                    continue
            if p_end is not None and p_end not in chosen:
                chosen[p_end] = item

    out: list[dict[str, Any]] = []
    for p_end in sorted(chosen.keys(), reverse=True)[:4]:
        item = chosen[p_end]
        xbrl_url = str(item.get("xbrl") or "").strip()
        is_cons = str(item.get("consolidated") or "").lower() == "consolidated"
        xml_text = fetch_fast(xbrl_url, timeout_sec=20)
        if not xml_text:
            continue
        try:
            parsed = FilingResult.from_xbrl(xml_text, symbol=sym, is_consolidated=is_cons)
        except Exception:
            continue
        raw_facts = dict(parsed.raw_facts or {})
        rev_val = parsed.q_revenue
        pat_val = parsed.q_pat
        ebitda_val = None if is_bank else parsed.q_ebitda
        if rev_val is None:
            for bank_key in ("InterestEarned", "TotalIncome"):
                cand = _extract_raw_fact(raw_facts, bank_key)
                if cand is not None:
                    rev_val = cand
                    raw_facts["taxonomy"] = "BANKING"
                    break
        if pat_val is None:
            for pat_key in (
                "NetProfitLossForPeriod",
                "ProfitLossForPeriod",
                "ProfitLossForThePeriod",
            ):
                cand = _extract_raw_fact(raw_facts, pat_key)
                if cand is not None:
                    pat_val = cand
                    break
        rev = _to_dec(rev_val)
        pat = _to_dec(pat_val)
        if rev is None and pat is None:
            continue
        ebitda = _to_dec(ebitda_val)
        assets = _to_dec(parsed.bs_total_assets)
        de_ratio = _to_dec(parsed.debt_equity_ratio)
        actual_end = parsed.period_end or p_end
        est_avail = actual_end + timedelta(days=45)
        raw_facts["provider"] = "nse_integrated_xbrl_api"
        raw_facts["filing_date_estimated"] = True
        out.append(
            {
                "symbol": sym,
                "period_end": actual_end,
                "is_consolidated": True,
                "revenue": _q2(rev) if rev is not None else None,
                "pat": _q2(pat) if pat is not None else None,
                "ebitda": _q2(ebitda) if ebitda is not None else None,
                "total_assets": _q2(assets) if assets is not None else None,
                "debt_equity_ratio": _q4(de_ratio) if de_ratio is not None else None,
                "operating_cash_flow": None,
                "free_cash_flow": None,
                "total_debt": None,
                "total_equity": None,
                "data_source": "EXCHANGE_API_FALLBACK",
                "raw_facts": raw_facts,
                "source_file": xbrl_url.rsplit("/", 1)[-1],
                "filing_available_at": datetime(
                    est_avail.year, est_avail.month, est_avail.day, tzinfo=timezone.utc
                ),
            }
        )
    return out


def _is_bank_symbol(symbol: str) -> bool:
    try:
        from extensions.universe import NIFTY50_SECTOR_MAP

        return NIFTY50_SECTOR_MAP.get(symbol.upper()) == "BANKING"
    except Exception:
        return False


def sync_company_financials(
    symbol: str,
    *,
    force: bool = False,
    db_dsn: Optional[str] = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Fetch & upsert Tier-2 yfinance quarterly financials (24h Redis cached)."""
    sym = symbol.strip().upper()
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    rclient: Optional[redis.Redis] = None
    cache_key = f"{CACHE_PREFIX}{sym}"
    if use_cache and not force:
        try:
            rclient = redis.from_url(
                os.environ.get("REDIS_URL", DEFAULT_REDIS_URL),
                socket_connect_timeout=2,
                socket_timeout=2,
                decode_responses=True,
            )
            if rclient.get(cache_key):
                return {"symbol": sym, "status": "CACHED_SKIP", "rows_written": 0}
        except Exception:
            rclient = None

    try:
        import yfinance as yf

        ticker = yf.Ticker(sym if sym.endswith(".NS") else f"{sym}.NS")
        inc = ticker.get_income_stmt(freq="quarterly")
        bs = ticker.get_balancesheet(freq="quarterly")
        cf = ticker.get_cashflow(freq="quarterly")
        cf_y = ticker.get_cashflow(freq="yearly") if (cf is None or cf.empty) else None
    except Exception as exc:
        return {
            "symbol": sym,
            "status": "FETCH_ERROR",
            "rows_written": 0,
            "error": type(exc).__name__,
        }

    records = parse_yfinance_statements(
        sym,
        income_df=inc,
        balance_df=bs,
        cashflow_df=cf,
        yearly_cashflow_df=cf_y,
        is_bank=_is_bank_symbol(sym),
    )

    latest_yf_date = max((r["period_end"] for r in records), default=None)
    stale_cutoff = date.today() - timedelta(days=180)
    used_exchange_api = False
    if latest_yf_date is None or latest_yf_date < stale_cutoff:
        api_records = fetch_exchange_api_quarterly_fallback(
            sym,
            is_bank=_is_bank_symbol(sym),
        )
        if api_records:
            existing_dates = {r["period_end"] for r in records}
            for api_rec in api_records:
                if api_rec["period_end"] not in existing_dates:
                    records.append(api_rec)
            used_exchange_api = True

    if not records:
        return {"symbol": sym, "status": "NO_DATA", "rows_written": 0}

    with psycopg.connect(dsn, connect_timeout=3) as conn:
        written = upsert_fallback_records(conn, records)
        conn.commit()

    if rclient is not None:
        try:
            rclient.setex(cache_key, CACHE_TTL_SECONDS, "1")
        except Exception:
            pass
    return {
        "symbol": sym,
        "status": "OK",
        "rows_parsed": len(records),
        "rows_written": written,
        "used_exchange_api_fallback": used_exchange_api,
    }
