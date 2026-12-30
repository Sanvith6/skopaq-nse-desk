"""Tests for offline Reg 31 SHP parser, FII/DII flow regimes & get_smart_money_signals."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from fastmcp import Client

from extensions.data_mcp_server import mcp
from extensions.flow_tracker import (
    classify_flow_regime,
    get_flow_regime_summary,
    upsert_daily_flow,
)
from extensions.shp_ingest import (
    DEFAULT_DB_DSN,
    evaluate_smart_money_flag,
    get_shp_signal,
    parse_shp_xml,
    upsert_shp_record,
)

TEST_SYM = "TSTSHP"


def _make_shp_xml(
    period_end: str,
    promoter: str,
    pledge: str,
    fpi1: str,
    fpi2: str,
    dii: str,
    retail: str,
    shares: int,
) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:in-bse-shp="http://www.bseindia.com/xbrl/shp">
  <xbrli:context id="OneI">
    <xbrli:period><xbrli:instant>{period_end}</xbrli:instant></xbrli:period>
  </xbrli:context>
  <in-bse-shp:PromoterAndPromoterGroupPercentage>{promoter}</in-bse-shp:PromoterAndPromoterGroupPercentage>
  <in-bse-shp:PercentageOfSharesPledgedOrOtherwiseEncumbered>{pledge}</in-bse-shp:PercentageOfSharesPledgedOrOtherwiseEncumbered>
  <in-bse-shp:ForeignPortfolioInvestorsCategoryIPct>{fpi1}</in-bse-shp:ForeignPortfolioInvestorsCategoryIPct>
  <in-bse-shp:ForeignPortfolioInvestorsCategoryIIPct>{fpi2}</in-bse-shp:ForeignPortfolioInvestorsCategoryIIPct>
  <in-bse-shp:DomesticInstitutionsPercentage>{dii}</in-bse-shp:DomesticInstitutionsPercentage>
  <in-bse-shp:PublicShareholdingPercentage>{retail}</in-bse-shp:PublicShareholdingPercentage>
  <in-bse-shp:TotalNumberOfShares>{shares}</in-bse-shp:TotalNumberOfShares>
</xbrli:xbrl>
"""


@pytest.fixture()
def isolated_sm_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM shareholding_patterns WHERE symbol = %s", (TEST_SYM,))
            cur.execute("DELETE FROM fii_dii_daily_flows WHERE source = 'test_fixture'")
        conn.commit()
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM shareholding_patterns WHERE symbol = %s", (TEST_SYM,))
                cur.execute("DELETE FROM fii_dii_daily_flows WHERE source = 'test_fixture'")
            conn.commit()


def test_parse_shp_xml_sums_fpi_cat1_and_cat2() -> None:
    xml = _make_shp_xml("2026-09-30", "50.25", "0.00", "18.10", "4.40", "15.25", "12.00", 1000000)
    rec = parse_shp_xml(xml, symbol=TEST_SYM)
    assert rec.symbol == TEST_SYM
    assert rec.period_end == date(2026, 9, 30)
    assert rec.promoter_pct == Decimal("50.2500")
    assert rec.promoter_pledge_pct == Decimal("0.0000")
    assert rec.fii_fpi_pct == Decimal("22.5000")
    assert rec.dii_mf_pct == Decimal("15.2500")
    assert rec.retail_pct == Decimal("12.0000")
    assert rec.total_shares == 1000000
    assert rec.filing_available_at is not None


def test_promoter_pledge_red_alert_and_inst_accum_green(isolated_sm_db: str) -> None:
    q1 = parse_shp_xml(
        _make_shp_xml("2026-06-30", "50.00", "0.00", "15.00", "5.00", "15.00", "15.00", 1000000),
        symbol=TEST_SYM,
    )
    q2_green = parse_shp_xml(
        _make_shp_xml("2026-09-30", "50.00", "0.00", "16.00", "5.00", "16.00", "13.00", 1000000),
        symbol=TEST_SYM,
    )
    with psycopg.connect(isolated_sm_db) as conn:
        upsert_shp_record(conn, q1)
        upsert_shp_record(conn, q2_green)
        conn.commit()
    sig_g = get_shp_signal(TEST_SYM, db_dsn=isolated_sm_db)
    assert sig_g["status"] == "OK"
    assert sig_g["grade"] == "GREEN"
    assert sig_g["qoq_deltas_pp"]["fii_fpi_pp"] == "1.00"
    assert sig_g["qoq_deltas_pp"]["dii_mf_pp"] == "1.00"

    # Now add Q3 with a NEW promoter pledge -> RED alert
    q3_red = parse_shp_xml(
        _make_shp_xml("2026-12-31", "50.00", "3.50", "16.00", "5.00", "16.00", "13.00", 1000000),
        symbol=TEST_SYM,
    )
    with psycopg.connect(isolated_sm_db) as conn:
        upsert_shp_record(conn, q3_red)
        conn.commit()
    sig_r = get_shp_signal(TEST_SYM, db_dsn=isolated_sm_db)
    assert sig_r["grade"] == "RED"
    assert "pledge" in sig_r["reason"].lower()


def test_dilution_prevents_false_promoter_drop_red_alert() -> None:
    grade, reason = evaluate_smart_money_flag(
        promoter_qoq_pp=Decimal("-2.50"),
        pledge_pct=Decimal("0.00"),
        prev_pledge_pct=Decimal("0.00"),
        pledge_qoq_pp=Decimal("0.00"),
        fii_qoq_pp=Decimal("0.20"),
        dii_qoq_pp=Decimal("0.10"),
        dilution_detected=True,
    )
    assert grade == "YELLOW"
    assert "dilution" in reason.lower()


def test_all_four_fii_dii_flow_regimes_and_mcp_tool(isolated_sm_db: str) -> None:
    assert classify_flow_regime(Decimal("1200"), Decimal("800")) == "TWIN_INFLOW"
    assert classify_flow_regime(Decimal("-1200"), Decimal("1500")) == "DOMESTIC_ABSORPTION"
    assert classify_flow_regime(Decimal("2000"), Decimal("-500")) == "FOREIGN_ROTATION"
    assert classify_flow_regime(Decimal("-900"), Decimal("-400")) == "TWIN_OUTFLOW"

    with psycopg.connect(isolated_sm_db) as conn:
        upsert_daily_flow(
            conn,
            trade_date=date(2026, 12, 29),
            fii_buy_cr=Decimal("10000"),
            fii_sell_cr=Decimal("11200"),
            fii_net_cr=Decimal("-1200"),
            dii_buy_cr=Decimal("12000"),
            dii_sell_cr=Decimal("10500"),
            dii_net_cr=Decimal("1500"),
            source="test_fixture",
        )
        conn.commit()
    summary = get_flow_regime_summary(db_dsn=isolated_sm_db)
    assert summary["regime_1d"] == "DOMESTIC_ABSORPTION"
    assert summary["fii_net_5d_cr"] == "-1200.00"
    assert summary["dii_net_5d_cr"] == "1500.00"

    async def _call() -> dict:
        async with Client(mcp) as c:
            res = await c.call_tool("get_smart_money_signals", {"symbol": TEST_SYM})
            return json.loads(res.content[0].text)

    mcp_out = asyncio.run(_call())
    assert mcp_out["shareholding"]["status"] == "NO_SHP_DATA"
    assert mcp_out["macro_flows"]["regime_1d"] == "DOMESTIC_ABSORPTION"
