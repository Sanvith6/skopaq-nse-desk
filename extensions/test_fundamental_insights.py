"""Unit & MCP tests for derived fundamental insights & beginner scorecard."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal

from fastmcp import Client

from extensions.data_mcp_server import mcp
from extensions.fundamental_insights import build_stock_scorecard, compute_xbrl_metrics


def _make_row(
    period_end: date,
    rev_cr: str,
    pat_cr: str,
    ebitda_cr: str,
    de: str,
    src: str = "TST_Q.xml",
) -> tuple:
    cr = Decimal("10000000")
    return (
        period_end,
        Decimal(rev_cr) * cr,
        Decimal(pat_cr) * cr,
        Decimal(ebitda_cr) * cr,
        Decimal(de),
        datetime(2026, 11, 10, tzinfo=timezone.utc),
        src,
    )


def test_xbrl_yoy_qoq_and_margins_decimal_math() -> None:
    # Ordered period_end DESC (5 quarters so YoY uses index 4)
    rows = [
        _make_row(date(2026, 9, 30), "1200", "180", "240", "0.40"),
        _make_row(date(2026, 6, 30), "1000", "150", "200", "0.42"),
        _make_row(date(2026, 3, 31), "1050", "140", "210", "0.45"),
        _make_row(date(2025, 12, 31), "1020", "130", "195", "0.47"),
        _make_row(date(2025, 9, 30), "1000", "120", "200", "0.50"),
    ]
    metrics = compute_xbrl_metrics(rows)
    assert metrics["status"] == "OK"
    assert metrics["revenue_cr"] == "1200.00"
    assert metrics["pat_cr"] == "180.00"
    assert metrics["ebitda_cr"] == "240.00"
    assert metrics["revenue_qoq_pct"] == "20.00"
    assert metrics["revenue_yoy_pct"] == "20.00"
    assert metrics["pat_qoq_pct"] == "20.00"
    assert metrics["pat_yoy_pct"] == "50.00"
    assert metrics["operating_margin_pct"] == "20.00"
    assert metrics["net_margin_pct"] == "15.00"
    assert metrics["debt_equity_ratio"] == "0.4000"


def test_no_xbrl_data_never_fabricates_numbers() -> None:
    card = build_stock_scorecard(
        "TSTNOXBRL",
        xbrl_rows_override=[],
        valuation_fetcher=lambda _s: {"info": {}, "calendar": None},
        use_cache=False,
        today=date(2026, 12, 29),
    )
    assert card["xbrl"]["status"] == "NO_XBRL_DATA"
    assert card["xbrl"]["revenue_cr"] is None
    assert card["xbrl"]["pat_cr"] is None
    assert card["pillars"]["business_growth"]["grade"] == "NO_DATA"
    assert card["pillars"]["profitability_debt"]["grade"] == "NO_DATA"
    assert card["pillars"]["valuation"]["grade"] == "NO_DATA"


def test_earnings_within_15_trading_days_triggers_red_event_safety() -> None:
    rows = [
        _make_row(date(2026, 9, 30), "1200", "180", "240", "0.40"),
        _make_row(date(2026, 6, 30), "1000", "150", "200", "0.42"),
        _make_row(date(2026, 3, 31), "1050", "140", "210", "0.45"),
        _make_row(date(2025, 12, 31), "1020", "130", "195", "0.47"),
        _make_row(date(2025, 9, 30), "1000", "120", "200", "0.50"),
    ]
    tech = {"available": True, "momentum_rank": 1, "adv_20d_crore": "250.00"}
    card = build_stock_scorecard(
        "TSTEWARN",
        technicals=tech,
        nsei_bullish=True,
        xbrl_rows_override=rows,
        valuation_fetcher=lambda _s: {
            "info": {
                "trailingPE": 22.5,
                "priceToBook": 3.1,
                "returnOnEquity": 0.19,
                "marketCap": 500000000000,
                "currentPrice": 950.0,
                "fiftyTwoWeekHigh": 1000.0,
            },
            "calendar": {"Earnings Date": [date(2027, 1, 12)]},
        },
        use_cache=False,
        today=date(2026, 12, 29),
    )
    assert card["valuation"]["earnings_within_15_trading_days"] is True
    assert card["valuation"]["distance_from_52w_high_pct"] == "-5.00"
    assert card["valuation"]["market_cap_crore"] == "50000.00"
    assert card["pillars"]["business_growth"]["grade"] == "GREEN"
    assert card["pillars"]["profitability_debt"]["grade"] == "GREEN"
    assert card["pillars"]["valuation"]["grade"] == "GREEN"
    assert card["pillars"]["trend_momentum"]["grade"] == "GREEN"
    assert card["pillars"]["event_safety"]["grade"] == "RED"
    assert card["overall_grade"] == "RED"


def test_green_grade_when_all_pillars_healthy_and_earnings_far() -> None:
    rows = [
        _make_row(date(2026, 9, 30), "1200", "180", "240", "0.30"),
        _make_row(date(2026, 6, 30), "1000", "150", "200", "0.32"),
        _make_row(date(2026, 3, 31), "1050", "140", "210", "0.35"),
        _make_row(date(2025, 12, 31), "1020", "130", "195", "0.37"),
        _make_row(date(2025, 9, 30), "1000", "120", "200", "0.40"),
    ]
    tech = {"available": True, "momentum_rank": 1, "adv_20d_crore": "300.00"}
    card = build_stock_scorecard(
        "TSTGREEN",
        technicals=tech,
        nsei_bullish=True,
        xbrl_rows_override=rows,
        valuation_fetcher=lambda _s: {
            "info": {
                "trailingPE": 21.0,
                "priceToBook": 2.8,
                "returnOnEquity": 0.21,
                "marketCap": 600000000000,
                "currentPrice": 980.0,
                "fiftyTwoWeekHigh": 1000.0,
            },
            "calendar": {"Earnings Date": [date(2027, 2, 10)]},
        },
        use_cache=False,
        today=date(2026, 12, 29),
    )
    assert card["valuation"]["earnings_within_15_trading_days"] is False
    assert card["pillars"]["event_safety"]["grade"] == "GREEN"
    assert card["overall_grade"] == "GREEN"


def test_mcp_tool_get_beginner_stock_scorecard() -> None:
    async def _run() -> dict:
        async with Client(mcp) as client:
            res = await client.call_tool("get_beginner_stock_scorecard", {"symbol": ""})
            return json.loads(res.content[0].text)

    data = asyncio.run(_run())
    assert data["overall_grade"] == "NO_DATA"
    assert data["xbrl"]["status"] == "NO_XBRL_DATA"
