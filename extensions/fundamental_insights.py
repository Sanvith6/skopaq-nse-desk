"""Derived fundamental, valuation & event-risk scorecard (strictly Decimal math).

Read-only research helper combining:
  - Verified PostgreSQL `quarterly_financials` (XBRL)
  - Optional public valuation & calendar metadata (`yfinance`, 12h Redis cache)
  - Technical / regime context passed from context packets or callers

Never fabricates financial figures: missing XBRL rows return None / "NO_XBRL_DATA".
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable, Optional

import psycopg
import redis

from extensions.nse_calendar import count_trading_days

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
VALUATION_CACHE_PREFIX = "skopaq:valuation:"
VALUATION_CACHE_TTL_SECONDS = 43200  # 12 hours

CRORE = Decimal("10000000")
TWO_DP = Decimal("0.01")
FOUR_DP = Decimal("0.0001")
ZERO = Decimal("0")
HUNDRED = Decimal("100")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _q4(value: Decimal) -> Decimal:
    return value.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def _to_decimal(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return dec if dec.is_finite() else None


def _pct_change(current: Optional[Decimal], prior: Optional[Decimal]) -> Optional[Decimal]:
    if current is None or prior is None or prior <= ZERO:
        return None
    return _q2(((current - prior) / prior) * HUNDRED)


def _margin_pct(numerator: Optional[Decimal], revenue: Optional[Decimal]) -> Optional[Decimal]:
    if numerator is None or revenue is None or revenue <= ZERO:
        return None
    return _q2((numerator / revenue) * HUNDRED)


def _get_db_dsn(db_dsn: Optional[str] = None) -> str:
    return db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)


def _get_redis_client() -> Optional[redis.Redis]:
    url = os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)
    try:
        return redis.from_url(
            url,
            socket_timeout=2,
            socket_connect_timeout=2,
            decode_responses=True,
        )
    except Exception:
        return None


def compute_xbrl_metrics(rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    """Compute Decimal fundamental metrics from DB rows ordered by period_end DESC.

    Expected tuple order:
      (period_end, revenue, pat, ebitda, debt_equity_ratio, filing_available_at, source_file)
    """
    if not rows:
        return {
            "status": "NO_XBRL_DATA",
            "quarters_available": 0,
            "period_end": None,
            "filing_available_at": None,
            "source_file": None,
            "revenue_cr": None,
            "pat_cr": None,
            "ebitda_cr": None,
            "revenue_qoq_pct": None,
            "revenue_yoy_pct": None,
            "pat_qoq_pct": None,
            "pat_yoy_pct": None,
            "operating_margin_pct": None,
            "net_margin_pct": None,
            "debt_equity_ratio": None,
        }

    p_end, rev_raw, pat_raw, ebitda_raw, de_raw, filing_avail, src = rows[0][:7]
    data_source = rows[0][7] if len(rows[0]) >= 8 and rows[0][7] else "EXCHANGE_XBRL"
    rev = _to_decimal(rev_raw)
    pat = _to_decimal(pat_raw)
    ebitda = _to_decimal(ebitda_raw)
    de_ratio = _to_decimal(de_raw)

    prev_rev = _to_decimal(rows[1][1]) if len(rows) >= 2 else None
    prev_pat = _to_decimal(rows[1][2]) if len(rows) >= 2 else None
    yoy_rev = _to_decimal(rows[4][1]) if len(rows) >= 5 else None
    yoy_pat = _to_decimal(rows[4][2]) if len(rows) >= 5 else None

    rev_qoq = _pct_change(rev, prev_rev)
    pat_qoq = _pct_change(pat, prev_pat)
    rev_yoy = _pct_change(rev, yoy_rev)
    pat_yoy = _pct_change(pat, yoy_pat)
    op_margin = _margin_pct(ebitda, rev)
    net_margin = _margin_pct(pat, rev)

    return {
        "status": "OK",
        "quarters_available": len(rows),
        "period_end": p_end.isoformat() if isinstance(p_end, date) else str(p_end),
        "filing_available_at": (
            filing_avail.isoformat() if isinstance(filing_avail, datetime) else None
        ),
        "source_file": src,
        "data_source": data_source,
        "revenue_cr": str(_q2(rev / CRORE)) if rev is not None else None,
        "pat_cr": str(_q2(pat / CRORE)) if pat is not None else None,
        "ebitda_cr": str(_q2(ebitda / CRORE)) if ebitda is not None else None,
        "revenue_qoq_pct": str(rev_qoq) if rev_qoq is not None else None,
        "revenue_yoy_pct": str(rev_yoy) if rev_yoy is not None else None,
        "pat_qoq_pct": str(pat_qoq) if pat_qoq is not None else None,
        "pat_yoy_pct": str(pat_yoy) if pat_yoy is not None else None,
        "operating_margin_pct": str(op_margin) if op_margin is not None else None,
        "net_margin_pct": str(net_margin) if net_margin is not None else None,
        "debt_equity_ratio": str(_q4(de_ratio)) if de_ratio is not None else None,
    }


def _query_xbrl_rows(symbol: str, db_dsn: Optional[str] = None) -> list[tuple[Any, ...]]:
    sql = """
        SELECT
            period_end,
            revenue,
            pat,
            ebitda,
            debt_equity_ratio,
            filing_available_at,
            source_file,
            data_source
        FROM quarterly_financials
        WHERE symbol = %s
        ORDER BY period_end DESC
        LIMIT 8
    """
    try:
        with psycopg.connect(_get_db_dsn(db_dsn), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (symbol,))
                return cur.fetchall()
    except Exception:
        return []


def _extract_next_earnings_date(calendar_obj: Any) -> Optional[date]:
    if not calendar_obj:
        return None
    raw_val: Any = None
    if isinstance(calendar_obj, dict):
        raw_val = calendar_obj.get("Earnings Date")
        if isinstance(raw_val, (list, tuple)) and raw_val:
            raw_val = raw_val[0]
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    if isinstance(raw_val, str):
        try:
            return date.fromisoformat(raw_val[:10])
        except ValueError:
            return None
    return None


def _compute_earnings_flag(
    next_earnings_dt: Optional[date],
    *,
    today: Optional[date] = None,
) -> bool:
    if next_earnings_dt is None:
        return False
    ref = today or datetime.now(timezone.utc).date()
    if next_earnings_dt < ref:
        return False
    sessions_away = count_trading_days(ref, next_earnings_dt)
    return sessions_away <= 15


def _empty_valuation(source: str = "unavailable") -> dict[str, Any]:
    return {
        "source": source,
        "pe_ratio": None,
        "pb_ratio": None,
        "roe_pct": None,
        "market_cap_crore": None,
        "distance_from_52w_high_pct": None,
        "next_earnings_date": None,
        "earnings_within_15_trading_days": False,
    }


def fetch_valuation_metadata(
    symbol: str,
    *,
    use_cache: bool = True,
    fetcher: Optional[Callable[[str], dict[str, Any]]] = None,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Fetch public valuation & upcoming earnings metadata with 12h Redis cache."""
    sym = symbol.strip().upper()
    cache_key = f"{VALUATION_CACHE_PREFIX}{sym}"
    rclient = _get_redis_client() if (use_cache and fetcher is None) else None

    if rclient is not None:
        try:
            cached = rclient.get(cache_key)
            if cached:
                data = json.loads(cached)
                nxt_str = data.get("next_earnings_date")
                nxt_dt = date.fromisoformat(nxt_str) if nxt_str else None
                data["earnings_within_15_trading_days"] = _compute_earnings_flag(
                    nxt_dt, today=today
                )
                data["source"] = "cache"
                return data
        except Exception:
            pass

    if fetcher is not None:
        raw = fetcher(sym)
    else:
        try:
            import yfinance as yf

            ticker = yf.Ticker(sym if sym.endswith(".NS") else f"{sym}.NS")
            info = ticker.info or {}
            cal = None
            try:
                cal = ticker.calendar
            except Exception:
                cal = None
            raw = {"info": info, "calendar": cal}
        except Exception:
            return _empty_valuation("offline")

    info = raw.get("info") if isinstance(raw, dict) else {}
    cal = raw.get("calendar") if isinstance(raw, dict) else None
    if not isinstance(info, dict):
        info = {}

    pe = _to_decimal(info.get("trailingPE"))
    pb = _to_decimal(info.get("priceToBook"))
    roe_raw = _to_decimal(info.get("returnOnEquity"))
    roe_pct = _q2(roe_raw * HUNDRED) if roe_raw is not None else None
    mcap_raw = _to_decimal(info.get("marketCap"))
    mcap_cr = _q2(mcap_raw / CRORE) if mcap_raw is not None else None

    cur_price = _to_decimal(info.get("currentPrice") or info.get("regularMarketPrice"))
    high_52w = _to_decimal(info.get("fiftyTwoWeekHigh"))
    dist_52w: Optional[Decimal] = None
    if cur_price is not None and high_52w is not None and high_52w > ZERO:
        dist_52w = _q2(((cur_price - high_52w) / high_52w) * HUNDRED)

    next_earn_dt = _extract_next_earnings_date(cal)
    payload = {
        "source": "live" if fetcher is None else "injected",
        "pe_ratio": str(_q2(pe)) if pe is not None else None,
        "pb_ratio": str(_q2(pb)) if pb is not None else None,
        "roe_pct": str(roe_pct) if roe_pct is not None else None,
        "market_cap_crore": str(mcap_cr) if mcap_cr is not None else None,
        "distance_from_52w_high_pct": str(dist_52w) if dist_52w is not None else None,
        "next_earnings_date": next_earn_dt.isoformat() if next_earn_dt else None,
        "earnings_within_15_trading_days": _compute_earnings_flag(next_earn_dt, today=today),
    }

    if rclient is not None:
        try:
            rclient.setex(cache_key, VALUATION_CACHE_TTL_SECONDS, json.dumps(payload))
        except Exception:
            pass
    return payload


def _grade_business_growth(xbrl: dict[str, Any]) -> dict[str, str]:
    if xbrl.get("status") != "OK":
        return {
            "grade": "NO_DATA",
            "reason": "XBRL quarterly filings missing; revenue and profit growth unverified.",
        }
    rev_yoy = _to_decimal(xbrl.get("revenue_yoy_pct"))
    pat_yoy = _to_decimal(xbrl.get("pat_yoy_pct"))
    rev_qoq = _to_decimal(xbrl.get("revenue_qoq_pct"))
    pat_qoq = _to_decimal(xbrl.get("pat_qoq_pct"))

    # Prefer YoY when 5+ quarters exist; fall back to QoQ cleanly
    r_ref = rev_yoy if rev_yoy is not None else rev_qoq
    p_ref = pat_yoy if pat_yoy is not None else pat_qoq
    basis = "YoY" if (rev_yoy is not None or pat_yoy is not None) else "QoQ"

    if r_ref is None and p_ref is None:
        return {
            "grade": "YELLOW",
            "reason": "Only 1 quarter loaded; need 2+ quarters for QoQ or 5+ for YoY growth.",
        }
    if (r_ref is not None and r_ref >= Decimal("10")) and (
        p_ref is not None and p_ref >= Decimal("10")
    ):
        return {
            "grade": "GREEN",
            "reason": f"Strong {basis} expansion: Revenue {r_ref}%, Profit {p_ref}%.",
        }
    if (r_ref is not None and r_ref < ZERO) or (p_ref is not None and p_ref < Decimal("-5")):
        return {
            "grade": "RED",
            "reason": f"Declining {basis} trend: Revenue {r_ref}%, Profit {p_ref}%.",
        }
    return {
        "grade": "YELLOW",
        "reason": f"Modest or mixed {basis} growth: Revenue {r_ref}%, Profit {p_ref}%.",
    }


def _grade_profitability_debt(xbrl: dict[str, Any]) -> dict[str, str]:
    if xbrl.get("status") != "OK":
        return {
            "grade": "NO_DATA",
            "reason": "Margins and Debt/Equity unavailable without XBRL filings.",
        }
    op_m = _to_decimal(xbrl.get("operating_margin_pct"))
    net_m = _to_decimal(xbrl.get("net_margin_pct"))
    de = _to_decimal(xbrl.get("debt_equity_ratio"))

    if (net_m is not None and net_m < ZERO) or (de is not None and de > Decimal("1.5")):
        return {
            "grade": "RED",
            "reason": (
                f"Weak profitability or high leverage (Net margin {net_m}%, D/E {de})."
            ),
        }
    if (
        (op_m is not None and op_m >= Decimal("15"))
        and (net_m is not None and net_m >= Decimal("8"))
        and (de is None or de <= Decimal("0.8"))
    ):
        return {
            "grade": "GREEN",
            "reason": f"Healthy margins and low debt (Op {op_m}%, Net {net_m}%, D/E {de}).",
        }
    return {
        "grade": "YELLOW",
        "reason": f"Adequate margins or moderate debt (Op {op_m}%, Net {net_m}%, D/E {de}).",
    }


def _grade_valuation(val: dict[str, Any]) -> dict[str, str]:
    pe = _to_decimal(val.get("pe_ratio"))
    dist = _to_decimal(val.get("distance_from_52w_high_pct"))
    if pe is None and dist is None:
        return {
            "grade": "NO_DATA",
            "reason": "Public valuation metadata unavailable (offline or not provided).",
        }
    if pe is not None and pe > Decimal("55"):
        return {
            "grade": "RED",
            "reason": f"Expensive trailing P/E ({pe}x); limited margin of safety.",
        }
    if pe is not None and pe <= Decimal("28"):
        return {
            "grade": "GREEN",
            "reason": (
                f"Reasonable trailing P/E ({pe}x), {dist}% from 52-week high."
                if dist is not None
                else f"Reasonable trailing P/E ({pe}x)."
            ),
        }
    return {
        "grade": "YELLOW",
        "reason": f"Full valuation (P/E {pe}x, {dist}% from 52-week high).",
    }


def _grade_trend_momentum(
    technicals: Optional[dict[str, Any]],
    nsei_bullish: Optional[bool],
) -> dict[str, str]:
    if not technicals or not technicals.get("available"):
        return {
            "grade": "NO_DATA",
            "reason": "Historical technical data unavailable for momentum grading.",
        }
    rank = technicals.get("momentum_rank")
    adv_cr = _to_decimal(technicals.get("adv_20d_crore"))
    if nsei_bullish is False:
        return {
            "grade": "RED",
            "reason": "NIFTY 50 is below 200-SMA; broad market trend is defensive.",
        }
    if adv_cr is not None and adv_cr < Decimal("25"):
        return {
            "grade": "RED",
            "reason": f"Low 20d liquidity (₹{adv_cr} Cr/day < ₹25 Cr minimum).",
        }
    if rank is not None and int(rank) <= 2:
        return {
            "grade": "GREEN",
            "reason": f"Top-tier momentum leader (Rank #{rank}), liquid at ₹{adv_cr} Cr/day.",
        }
    if rank is not None and int(rank) >= 4:
        return {
            "grade": "RED",
            "reason": f"Lagging momentum (Rank #{rank}); weak relative strength.",
        }
    return {
        "grade": "YELLOW",
        "reason": f"Mid-pack momentum (Rank #{rank}), liquid at ₹{adv_cr} Cr/day.",
    }


def _grade_event_safety(val: dict[str, Any]) -> dict[str, str]:
    nxt = val.get("next_earnings_date")
    within_15 = bool(val.get("earnings_within_15_trading_days"))
    if within_15 and nxt:
        return {
            "grade": "RED",
            "reason": f"Earnings due on {nxt} (within 15 trading days) — gap risk elevated.",
        }
    if nxt:
        return {
            "grade": "GREEN",
            "reason": f"Next earnings scheduled {nxt} (>15 trading days away).",
        }
    return {
        "grade": "YELLOW",
        "reason": "Next earnings date not published; verify NSE calendar manually.",
    }


def _overall_grade(pillars: dict[str, dict[str, str]]) -> str:
    grades = [p["grade"] for p in pillars.values()]
    non_empty = [g for g in grades if g != "NO_DATA"]
    if not non_empty:
        return "NO_DATA"
    if non_empty.count("RED") >= 2 or pillars["event_safety"]["grade"] == "RED":
        return "RED"
    if non_empty.count("GREEN") >= 3 and "RED" not in non_empty:
        return "GREEN"
    return "YELLOW"


def build_stock_scorecard(
    symbol: str,
    *,
    db_dsn: Optional[str] = None,
    technicals: Optional[dict[str, Any]] = None,
    nsei_bullish: Optional[bool] = None,
    xbrl_rows_override: Optional[list[tuple[Any, ...]]] = None,
    valuation_fetcher: Optional[Callable[[str], dict[str, Any]]] = None,
    use_cache: bool = True,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Build complete beginner-friendly fundamental + valuation + event scorecard."""
    sym = symbol.strip().upper()
    rows = xbrl_rows_override if xbrl_rows_override is not None else _query_xbrl_rows(sym, db_dsn)
    xbrl = compute_xbrl_metrics(rows)
    valuation = fetch_valuation_metadata(
        sym,
        use_cache=use_cache,
        fetcher=valuation_fetcher,
        today=today,
    )

    pillars = {
        "business_growth": _grade_business_growth(xbrl),
        "profitability_debt": _grade_profitability_debt(xbrl),
        "valuation": _grade_valuation(valuation),
        "trend_momentum": _grade_trend_momentum(technicals, nsei_bullish),
        "event_safety": _grade_event_safety(valuation),
    }
    from extensions.delivery_tracker import get_latest_delivery_signal
    from extensions.shp_ingest import get_shp_signal

    shp = get_shp_signal(sym, db_dsn=db_dsn)
    delivery = get_latest_delivery_signal(sym, db_dsn=db_dsn)
    pillars["smart_money"] = {
        "grade": shp["grade"],
        "reason": shp["reason"],
    }
    return {
        "symbol": sym,
        "overall_grade": _overall_grade(pillars),
        "xbrl": xbrl,
        "valuation": valuation,
        "smart_money": shp,
        "delivery": delivery,
        "pillars": pillars,
    }
