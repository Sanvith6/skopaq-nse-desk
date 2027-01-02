"""Daily FII / DII cash-market institutional flow regime tracker (strictly Decimal)."""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

import psycopg

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
TWO_DP = Decimal("0.01")
ZERO = Decimal("0")

NSE_FIIDII_API = "https://www.nseindia.com/api/fiidiiTradeReact"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

UPSERT_FLOW_SQL = """
INSERT INTO fii_dii_daily_flows (
    trade_date,
    fii_buy_cr,
    fii_sell_cr,
    fii_net_cr,
    dii_buy_cr,
    dii_sell_cr,
    dii_net_cr,
    regime_label,
    source,
    fetched_at
)
VALUES (
    %(trade_date)s,
    %(fii_buy_cr)s,
    %(fii_sell_cr)s,
    %(fii_net_cr)s,
    %(dii_buy_cr)s,
    %(dii_sell_cr)s,
    %(dii_net_cr)s,
    %(regime_label)s,
    %(source)s,
    NOW()
)
ON CONFLICT (trade_date) DO UPDATE SET
    fii_buy_cr = EXCLUDED.fii_buy_cr,
    fii_sell_cr = EXCLUDED.fii_sell_cr,
    fii_net_cr = EXCLUDED.fii_net_cr,
    dii_buy_cr = EXCLUDED.dii_buy_cr,
    dii_sell_cr = EXCLUDED.dii_sell_cr,
    dii_net_cr = EXCLUDED.dii_net_cr,
    regime_label = EXCLUDED.regime_label,
    source = EXCLUDED.source,
    fetched_at = NOW();
"""


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _to_dec(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return _q2(dec) if dec.is_finite() else None


def classify_flow_regime(
    fii_net_cr: Optional[Decimal],
    dii_net_cr: Optional[Decimal],
) -> str:
    """Classify the 4 institutional cash-flow regimes."""
    if fii_net_cr is None or dii_net_cr is None:
        return "NO_FLOW_DATA"
    if fii_net_cr > ZERO and dii_net_cr > ZERO:
        return "TWIN_INFLOW"
    if fii_net_cr < ZERO and dii_net_cr > ZERO:
        return "DOMESTIC_ABSORPTION"
    if fii_net_cr > ZERO and dii_net_cr < ZERO:
        return "FOREIGN_ROTATION"
    if fii_net_cr < ZERO and dii_net_cr < ZERO:
        return "TWIN_OUTFLOW"
    return "NEUTRAL"


def upsert_daily_flow(
    conn: psycopg.Connection[Any],
    *,
    trade_date: date,
    fii_buy_cr: Optional[Decimal],
    fii_sell_cr: Optional[Decimal],
    fii_net_cr: Optional[Decimal],
    dii_buy_cr: Optional[Decimal],
    dii_sell_cr: Optional[Decimal],
    dii_net_cr: Optional[Decimal],
    source: str = "nse_api",
) -> str:
    regime = classify_flow_regime(fii_net_cr, dii_net_cr)
    with conn.cursor() as cur:
        cur.execute(
            UPSERT_FLOW_SQL,
            {
                "trade_date": trade_date,
                "fii_buy_cr": fii_buy_cr,
                "fii_sell_cr": fii_sell_cr,
                "fii_net_cr": fii_net_cr,
                "dii_buy_cr": dii_buy_cr,
                "dii_sell_cr": dii_sell_cr,
                "dii_net_cr": dii_net_cr,
                "regime_label": regime,
                "source": source,
            },
        )
    return regime


def fetch_and_store_daily_flows(
    *,
    db_dsn: Optional[str] = None,
    timeout_sec: int = 12,
    use_stealth_fallback: bool = True,
) -> Optional[dict[str, Any]]:
    """Fetch provisional FII/DII cash-market flows via Scrapling (Tier A -> Tier B)."""
    import json

    from extensions.scrapling_client import fetch_fast, fetch_stealth_json

    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    payload: Any = None

    raw_text = fetch_fast(
        NSE_FIIDII_API,
        warmup_url="https://www.nseindia.com",
        timeout_sec=timeout_sec,
        headers=HEADERS,
    )
    if raw_text:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            payload = None

    if (not isinstance(payload, list) or not payload) and use_stealth_fallback:
        payload = fetch_stealth_json(
            "https://www.nseindia.com/reports/fii-dii",
            "fiidiiTradeReact",
            timeout_ms=30000,
        )

    if not isinstance(payload, list) or not payload:
        return None

    fii_row: Optional[dict[str, Any]] = None
    dii_row: Optional[dict[str, Any]] = None
    for item in payload:
        cat = str(item.get("category", "")).upper()
        if "FII" in cat or "FPI" in cat:
            fii_row = item
        elif "DII" in cat:
            dii_row = item
    if fii_row is None or dii_row is None:
        return None

    raw_dt = str(fii_row.get("date") or "").strip()
    try:
        trade_dt = datetime.strptime(raw_dt, "%d-%b-%Y").date()
    except ValueError:
        trade_dt = datetime.now(timezone.utc).date()

    fii_buy = _to_dec(fii_row.get("buyValue"))
    fii_sell = _to_dec(fii_row.get("sellValue"))
    fii_net = _to_dec(fii_row.get("netValue"))
    dii_buy = _to_dec(dii_row.get("buyValue"))
    dii_sell = _to_dec(dii_row.get("sellValue"))
    dii_net = _to_dec(dii_row.get("netValue"))

    with psycopg.connect(dsn, connect_timeout=3) as conn:
        regime = upsert_daily_flow(
            conn,
            trade_date=trade_dt,
            fii_buy_cr=fii_buy,
            fii_sell_cr=fii_sell,
            fii_net_cr=fii_net,
            dii_buy_cr=dii_buy,
            dii_sell_cr=dii_sell,
            dii_net_cr=dii_net,
            source="nse_fiidii_api",
        )
        conn.commit()
    return {
        "trade_date": trade_dt.isoformat(),
        "fii_net_cr": str(fii_net) if fii_net is not None else None,
        "dii_net_cr": str(dii_net) if dii_net is not None else None,
        "regime_label": regime,
    }


def get_flow_regime_summary(*, db_dsn: Optional[str] = None) -> dict[str, Any]:
    """Return 1d, 5d, and 20d rolling FII/DII net flows and macro regime labels."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    sql = """
        SELECT trade_date, fii_net_cr, dii_net_cr, regime_label, source
        FROM fii_dii_daily_flows
        ORDER BY trade_date DESC
        LIMIT 20
    """
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                rows = cur.fetchall()
    except Exception:
        rows = []

    if not rows:
        return {
            "status": "NO_FLOW_DATA",
            "latest_trade_date": None,
            "days_available": 0,
            "regime_1d": "NO_FLOW_DATA",
            "regime_5d": "NO_FLOW_DATA",
            "regime_20d": "NO_FLOW_DATA",
            "fii_net_1d_cr": None,
            "dii_net_1d_cr": None,
            "fii_net_5d_cr": None,
            "dii_net_5d_cr": None,
            "fii_net_20d_cr": None,
            "dii_net_20d_cr": None,
        }

    def _sum_window(slice_rows: list[tuple[Any, ...]]) -> tuple[Decimal, Decimal, str]:
        f_sum = _q2(sum((r[1] or ZERO for r in slice_rows), ZERO))
        d_sum = _q2(sum((r[2] or ZERO for r in slice_rows), ZERO))
        return f_sum, d_sum, classify_flow_regime(f_sum, d_sum)

    f1, d1, r1 = _sum_window(rows[:1])
    f5, d5, r5 = _sum_window(rows[:5])
    f20, d20, r20 = _sum_window(rows[:20])
    latest_dt = rows[0][0]
    return {
        "status": "OK",
        "latest_trade_date": (
            latest_dt.isoformat() if isinstance(latest_dt, date) else str(latest_dt)
        ),
        "days_available": len(rows),
        "regime_1d": r1,
        "regime_5d": r5,
        "regime_20d": r20,
        "fii_net_1d_cr": str(f1),
        "dii_net_1d_cr": str(d1),
        "fii_net_5d_cr": str(f5),
        "dii_net_5d_cr": str(d5),
        "fii_net_20d_cr": str(f20),
        "dii_net_20d_cr": str(d20),
    }
