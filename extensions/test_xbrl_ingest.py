"""Tests for offline NSE XBRL ingestion and PostgreSQL upsert."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg

from extensions.xbrl_ingest import (
    DEFAULT_DATABASE_URL,
    extract_symbol_from_filename,
    ingest_directory,
    parse_xbrl_file,
    to_decimal,
)

TEST_SYMBOL = "TSTXBRL"

SAMPLE_XBRL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl
    xmlns:xbrli="http://www.xbrl.org/2003/instance"
    xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
  <xbrli:context id="OneD">
    <xbrli:entity>
      <xbrli:identifier scheme="http://www.nseindia.com">TSTXBRL</xbrli:identifier>
    </xbrli:entity>
    <xbrli:period>
      <xbrli:startDate>2025-10-01</xbrli:startDate>
      <xbrli:endDate>2025-12-31</xbrli:endDate>
    </xbrli:period>
  </xbrli:context>
  <xbrli:context id="OneI">
    <xbrli:entity>
      <xbrli:identifier scheme="http://www.nseindia.com">TSTXBRL</xbrli:identifier>
    </xbrli:entity>
    <xbrli:period>
      <xbrli:instant>2025-12-31</xbrli:instant>
    </xbrli:period>
  </xbrli:context>
  <in-bse-fin:RevenueFromOperations
      contextRef="OneD" unitRef="INR" decimals="0"
  >2500000000.25</in-bse-fin:RevenueFromOperations>
  <in-bse-fin:ProfitBeforeExceptionalItemsAndTax
      contextRef="OneD" unitRef="INR" decimals="0"
  >400000000.10</in-bse-fin:ProfitBeforeExceptionalItemsAndTax>
  <in-bse-fin:DepreciationDepletionAndAmortisationExpense
      contextRef="OneD" unitRef="INR" decimals="0"
  >100000000.40</in-bse-fin:DepreciationDepletionAndAmortisationExpense>
  <in-bse-fin:ProfitLossForPeriod
      contextRef="OneD" unitRef="INR" decimals="0"
  >300000000.75</in-bse-fin:ProfitLossForPeriod>
  <in-bse-fin:EquityAndLiabilities
      contextRef="OneI" unitRef="INR" decimals="0"
  >9500000000.00</in-bse-fin:EquityAndLiabilities>
  <in-bse-fin:Equity
      contextRef="OneI" unitRef="INR" decimals="0"
  >5000000000.00</in-bse-fin:Equity>
  <in-bse-fin:CurrentFinancialLiabilities
      contextRef="OneI" unitRef="INR" decimals="0"
  >1000000000.00</in-bse-fin:CurrentFinancialLiabilities>
  <in-bse-fin:NoncurrentFinancialLiabilities
      contextRef="OneI" unitRef="INR" decimals="0"
  >1500000000.00</in-bse-fin:NoncurrentFinancialLiabilities>
  <in-bse-fin:CustomUnmappedMetric contextRef="OneD">hello-raw</in-bse-fin:CustomUnmappedMetric>
</xbrli:xbrl>
"""


def test_extract_symbol_from_filename() -> None:
    assert extract_symbol_from_filename(Path("reliance_Q3FY26.xml")) == "RELIANCE"
    assert extract_symbol_from_filename(Path("TCS_Q4FY25_consolidated.xml")) == "TCS"


def test_to_decimal_handles_missing_and_precision() -> None:
    assert to_decimal(None, Decimal("0.01")) is None
    assert to_decimal(123.456, Decimal("0.01")) == Decimal("123.46")
    assert to_decimal(0.5, Decimal("0.0001")) == Decimal("0.5000")


def test_parse_xbrl_file(tmp_path: Path) -> None:
    xml_path = tmp_path / f"{TEST_SYMBOL.lower()}_Q3FY26.xml"
    xml_path.write_text(SAMPLE_XBRL_XML, encoding="utf-8")

    record = parse_xbrl_file(xml_path, is_consolidated=True)

    assert record.symbol == TEST_SYMBOL
    assert record.period_end == date(2025, 12, 31)
    assert record.is_consolidated is True
    assert record.revenue == Decimal("2500000000.25")
    assert record.pat == Decimal("300000000.75")
    assert record.ebitda == Decimal("500000000.50")
    assert record.total_assets == Decimal("9500000000.00")
    assert record.debt_equity_ratio == Decimal("0.5000")
    assert record.source_file == xml_path.name
    assert isinstance(record.raw_facts, dict)
    assert "CustomUnmappedMetric" in record.raw_facts


def test_ingest_directory_upserts_and_cleans_up(tmp_path: Path) -> None:
    database_url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    xml_path = tmp_path / f"{TEST_SYMBOL}_Q3FY26.xml"
    xml_path.write_text(SAMPLE_XBRL_XML, encoding="utf-8")

    try:
        summaries = ingest_directory(tmp_path, database_url)
        assert len(summaries) == 1
        assert summaries[0]["status"] == "OK"

        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT symbol, period_end, is_consolidated, revenue, pat, ebitda,
                           total_assets, debt_equity_ratio, raw_facts, source_file, ingested_at
                    FROM quarterly_financials
                    WHERE symbol = %s AND period_end = %s AND is_consolidated = TRUE
                    """,
                    (TEST_SYMBOL, date(2025, 12, 31)),
                )
                row = cur.fetchone()

        assert row is not None
        (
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
            first_ingested_at,
        ) = row
        assert symbol == TEST_SYMBOL
        assert period_end == date(2025, 12, 31)
        assert is_consolidated is True
        assert revenue == Decimal("2500000000.25")
        assert pat == Decimal("300000000.75")
        assert ebitda == Decimal("500000000.50")
        assert total_assets == Decimal("9500000000.00")
        assert debt_equity_ratio == Decimal("0.5000")
        assert isinstance(raw_facts, dict)
        assert source_file == xml_path.name

        # Re-ingest updated revenue to verify ON CONFLICT DO UPDATE refreshes ingested_at
        updated_xml = SAMPLE_XBRL_XML.replace("2500000000.25", "2600000000.50")
        xml_path.write_text(updated_xml, encoding="utf-8")
        summaries_second = ingest_directory(tmp_path, database_url)
        assert len(summaries_second) == 1
        assert summaries_second[0]["status"] == "OK"

        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT revenue, ingested_at
                    FROM quarterly_financials
                    WHERE symbol = %s AND period_end = %s AND is_consolidated = TRUE
                    """,
                    (TEST_SYMBOL, date(2025, 12, 31)),
                )
                updated_row = cur.fetchone()

        assert updated_row is not None
        updated_revenue, second_ingested_at = updated_row
        assert updated_revenue == Decimal("2600000000.50")
        assert second_ingested_at >= first_ingested_at
    finally:
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM quarterly_financials WHERE symbol = %s",
                    (TEST_SYMBOL,),
                )
            conn.commit()


SAMPLE_BANKING_XBRL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl
    xmlns:xbrli="http://www.xbrl.org/2003/instance"
    xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
  <xbrli:context id="OneD">
    <xbrli:entity>
      <xbrli:identifier scheme="http://www.nseindia.com">TSTBANK</xbrli:identifier>
    </xbrli:entity>
    <xbrli:period>
      <xbrli:startDate>2026-07-01</xbrli:startDate>
      <xbrli:endDate>2026-09-30</xbrli:endDate>
    </xbrli:period>
  </xbrli:context>
  <xbrli:context id="OneI">
    <xbrli:entity>
      <xbrli:identifier scheme="http://www.nseindia.com">TSTBANK</xbrli:identifier>
    </xbrli:entity>
    <xbrli:period>
      <xbrli:instant>2026-09-30</xbrli:instant>
    </xbrli:period>
  </xbrli:context>
  <in-bse-fin:InterestEarned
      contextRef="OneD" unitRef="INR" decimals="0"
  >85000000000.50</in-bse-fin:InterestEarned>
  <in-bse-fin:NetProfitLossForPeriod
      contextRef="OneD" unitRef="INR" decimals="0"
  >16500000000.25</in-bse-fin:NetProfitLossForPeriod>
</xbrli:xbrl>
"""


def test_parse_banking_xbrl_maps_interest_earned_and_keeps_ebitda_null(tmp_path: Path) -> None:
    xml_path = tmp_path / "TSTBANK_Q2FY27.xml"
    xml_path.write_text(SAMPLE_BANKING_XBRL_XML, encoding="utf-8")

    record = parse_xbrl_file(xml_path, is_consolidated=True)

    assert record.symbol == "TSTBANK"
    assert record.period_end == date(2026, 9, 30)
    assert record.revenue == Decimal("85000000000.50")
    assert record.pat == Decimal("16500000000.25")
    assert record.ebitda is None
    assert record.filing_available_at is not None
    assert record.raw_facts.get("taxonomy") == "BANKING"

