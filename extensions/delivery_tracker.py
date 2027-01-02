"""Official NSE daily Delivery % microstructure tracker (strictly Decimal math).

Fetches `https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_<DDMMYYYY>.csv`
using Scrapling Tier-A client, enforces internal `DATE1` match guard (preventing silent
holiday/duplicate ingestion), computes trailing 20d avg delivery %, and classifies:
  ACCUMULATION | DISTRIBUTION | INTRADAY_CHURN | NORMAL
"""

from __future__ import annotations

import csv
import io
import os
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

import psycopg

from extensions.backtest_wfa import most_recent_completed_nse_day
from extensions.nse_calendar import is_nse_trading_day
from extensions.scrapling_client import fetch_fast
from extensions.universe import NIFTY50_SYMBOLS

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
BHAV_URL_TEMPLATE = (
    "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"
)

TWO_DP = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

UPSERT_DELIVERY_SQL = """
INSERT INTO daily_delivery_stats (
    symbol,
    trade_date,
    close_price,
    traded_qty,
    deliverable_qty,
    delivery_pct,
    avg_20d_delivery_pct,
    delivery_signal,
    source,
    fetched_at
)
VALUES (
    %(symbol)s,
    %(trade_date)s,
    %(close_price)s,
    %(traded_qty)s,
    %(deliverable_qty)s,
    %(delivery_pct)s,
    %(avg_20d_delivery_pct)s,
    %(delivery_signal)s,
    'nse_bhavdata_full',
    NOW()
)
ON CONFLICT (symbol, trade_date) DO UPDATE SET
    close_price = EXCLUDED.close_price,
    traded_qty = EXCLUDED.traded_qty,
    deliverable_qty = EXCLUDED.deliverable_qty,
    delivery_pct = EXCLUDED.delivery_pct,
    avg_20d_delivery_pct = EXCLUDED.avg_20d_delivery_pct,
    delivery_signal = EXCLUDED.delivery_signal,
    fetched_at = NOW();
"""


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _to_dec(raw: Any) -> Optional[Decimal]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in ("-", "NA", "N/A"):
        return None
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    return _q2(d) if d.is_finite() else None


def _to_int(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in ("-", "NA", "N/A"):
        return None
    try:
        return int(Decimal(s))
    except (InvalidOperation, ValueError):
        return None


def _parse_nse_date1(raw: str) -> Optional[date]:
    s = (raw or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def classify_delivery_signal(
    *,
    day_return_pct: Optional[Decimal],
    delivery_pct: Optional[Decimal],
    avg_20d_delivery_pct: Optional[Decimal],
) -> str:
    if delivery_pct is None or avg_20d_delivery_pct is None or avg_20d_delivery_pct <= ZERO:
        return "NO_DELIVERY_DATA"
    if delivery_pct < (avg_20d_delivery_pct * Decimal("0.75")):
        return "INTRADAY_CHURN"
    if delivery_pct >= (avg_20d_delivery_pct * Decimal("1.15")):
        if day_return_pct is not None and day_return_pct >= Decimal("0.50"):
            return "ACCUMULATION"
        if day_return_pct is not None and day_return_pct <= Decimal("-0.50"):
            return "DISTRIBUTION"
    return "NORMAL"


def parse_bhavdata_csv(
    csv_text: str,
    expected_date: date,
    *,
    symbols: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """Parse whitespace-padded `sec_bhavdata_full` CSV with strict internal DATE1 check."""
    if not csv_text or not csv_text.strip():
        return []
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        return []
    norm_fields = [f.strip().upper() for f in reader.fieldnames]
    allowed = {s.upper() for s in (symbols or set(NIFTY50_SYMBOLS))}

    out: list[dict[str, Any]] = []
    date_checked = False
    for raw_row in reader:
        row = {
            norm_fields[i]: (v.strip() if isinstance(v, str) else "")
            for i, v in enumerate(raw_row.values())
            if i < len(norm_fields)
        }
        series = row.get("SERIES", "").upper()
        if series != "EQ":
            continue
        dt_val = _parse_nse_date1(row.get("DATE1", ""))
        if dt_val is None:
            continue
        if not date_checked:
            if dt_val != expected_date:
                raise ValueError(
                    f"DATE1 mismatch in bhavcopy: expected {expected_date}, got {dt_val}"
                )
            date_checked = True
        elif dt_val != expected_date:
            continue

        sym = row.get("SYMBOL", "").upper()
        if sym not in allowed:
            continue
        close_p = _to_dec(row.get("CLOSE_PRICE"))
        prev_c = _to_dec(row.get("PREV_CLOSE"))
        ttl_qty = _to_int(row.get("TTL_TRD_QNTY"))
        deliv_qty = _to_int(row.get("DELIV_QTY"))
        deliv_pct = _to_dec(row.get("DELIV_PER"))
        day_ret: Optional[Decimal] = None
        if close_p is not None and prev_c is not None and prev_c > ZERO:
            day_ret = _q2(((close_p - prev_c) / prev_c) * HUNDRED)

        out.append(
            {
                "symbol": sym,
                "trade_date": expected_date,
                "close_price": close_p,
                "day_return_pct": day_ret,
                "traded_qty": ttl_qty,
                "deliverable_qty": deliv_qty,
                "delivery_pct": deliv_pct,
            }
        )
    return out


def recent_nse_trading_days(count: int = 25, end_date: Optional[date] = None) -> list[date]:
    end = end_date or most_recent_completed_nse_day()
    days: list[date] = []
    cur = end
    for _ in range(count * 3):
        if is_nse_trading_day(cur):
            days.append(cur)
            if len(days) >= count:
                break
        cur -= timedelta(days=1)
    return sorted(days)


def sync_delivery_stats(
    *,
    days: int = 25,
    symbols: Optional[set[str]] = None,
    db_dsn: Optional[str] = None,
) -> dict[str, Any]:
    """Backfill missing official NSE bhavcopy Delivery % stats for recent trading days."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    target_days = recent_nse_trading_days(count=days)
    existing_days: set[date] = set()
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT trade_date FROM daily_delivery_stats "
                    "GROUP BY trade_date HAVING COUNT(*) >= 10"
                )
                existing_days = {r[0] for r in cur.fetchall()}
    except Exception:
        pass

    fetched_days = 0
    rows_written = 0
    skipped_days = 0
    for td in target_days:
        if td in existing_days:
            skipped_days += 1
            continue
        url = BHAV_URL_TEMPLATE.format(ddmmyyyy=td.strftime("%d%m%Y"))
        csv_text = fetch_fast(url, timeout_sec=15)
        if not csv_text:
            continue
        try:
            parsed = parse_bhavdata_csv(csv_text, td, symbols=symbols)
        except ValueError:
            continue
        if not parsed:
            continue
        fetched_days += 1
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                for rec in parsed:
                    cur.execute(
                        "SELECT delivery_pct FROM daily_delivery_stats "
                        "WHERE symbol = %s AND trade_date < %s "
                        "ORDER BY trade_date DESC LIMIT 20",
                        (rec["symbol"], td),
                    )
                    hist = [r[0] for r in cur.fetchall() if r[0] is not None]
                    avg20 = (
                        _q2(sum(hist, ZERO) / Decimal(len(hist))) if len(hist) >= 3 else None
                    )
                    sig = classify_delivery_signal(
                        day_return_pct=rec["day_return_pct"],
                        delivery_pct=rec["delivery_pct"],
                        avg_20d_delivery_pct=avg20,
                    )
                    cur.execute(
                        UPSERT_DELIVERY_SQL,
                        {
                            "symbol": rec["symbol"],
                            "trade_date": rec["trade_date"],
                            "close_price": rec["close_price"],
                            "traded_qty": rec["traded_qty"],
                            "deliverable_qty": rec["deliverable_qty"],
                            "delivery_pct": rec["delivery_pct"],
                            "avg_20d_delivery_pct": avg20,
                            "delivery_signal": sig,
                        },
                    )
                    rows_written += 1
            conn.commit()
    return {
        "target_days": len(target_days),
        "skipped_days": skipped_days,
        "fetched_days": fetched_days,
        "rows_written": rows_written,
    }


def get_latest_delivery_signal(symbol: str, *, db_dsn: Optional[str] = None) -> dict[str, Any]:
    sym = symbol.strip().upper()
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT trade_date, delivery_pct, avg_20d_delivery_pct, delivery_signal
                    FROM daily_delivery_stats
                    WHERE symbol = %s
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """,
                    (sym,),
                )
                row = cur.fetchone()
    except Exception:
        row = None
    if row is None:
        return {
            "symbol": sym,
            "trade_date": None,
            "delivery_pct": None,
            "avg_20d_delivery_pct": None,
            "delivery_signal": "NO_DELIVERY_DATA",
        }
    return {
        "symbol": sym,
        "trade_date": row[0].isoformat() if isinstance(row[0], date) else str(row[0]),
        "delivery_pct": str(row[1]) if row[1] is not None else None,
        "avg_20d_delivery_pct": str(row[2]) if row[2] is not None else None,
        "delivery_signal": row[3],
    }
