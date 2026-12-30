"""Tests for Tier-2 auto_fundamentals, XBRL priority rule & BSE Reg 30 PDF fetcher."""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd
import psycopg
import pytest

from extensions.auto_fundamentals import (
    DEFAULT_DB_DSN,
    parse_yfinance_statements,
    upsert_fallback_records,
)
from extensions.bse_filings_fetcher import (
    classify_bse_announcement,
    download_and_validate_pdf,
    fetch_bse_company_pdfs,
)
from extensions.test_concall_ingest import _build_minimal_pdf
from extensions.xbrl_ingest import FinancialRecord, upsert_record

TEST_IND = "TSTAFIND"
TEST_BNK = "TSTAFBNK"


@pytest.fixture()
def isolated_af_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM quarterly_financials WHERE symbol IN (%s, %s)",
                (TEST_IND, TEST_BNK),
            )
            cur.execute("DELETE FROM concall_documents WHERE symbol = %s", (TEST_IND,))
        conn.commit()
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM quarterly_financials WHERE symbol IN (%s, %s)",
                    (TEST_IND, TEST_BNK),
                )
                cur.execute("DELETE FROM concall_documents WHERE symbol = %s", (TEST_IND,))
            conn.commit()


def test_parse_industrial_and_bank_yfinance_statements_decimal() -> None:
    cols = [pd.Timestamp("2026-09-30")]
    inc_ind = pd.DataFrame(
        {"Total Revenue": [2500_0000000], "Net Income": [300_0000000], "EBITDA": [500_0000000]},
        index=cols,
    ).T
    bs_ind = pd.DataFrame(
        {
            "Total Assets": [10000_0000000],
            "Total Debt": [1000_0000000],
            "Stockholders Equity": [5000_0000000],
        },
        index=cols,
    ).T
    cf_ind = pd.DataFrame(
        {"Operating Cash Flow": [450_0000000], "Free Cash Flow": [250_0000000]},
        index=cols,
    ).T
    ind_rows = parse_yfinance_statements(
        TEST_IND,
        income_df=inc_ind,
        balance_df=bs_ind,
        cashflow_df=cf_ind,
        is_bank=False,
    )
    assert len(ind_rows) == 1
    r = ind_rows[0]
    assert r["revenue"] == Decimal("25000000000.00")
    assert r["ebitda"] == Decimal("5000000000.00")
    assert r["operating_cash_flow"] == Decimal("450.00")
    assert r["free_cash_flow"] == Decimal("250.00")
    assert r["total_debt"] == Decimal("1000.00")
    assert r["total_equity"] == Decimal("5000.00")
    assert r["debt_equity_ratio"] == Decimal("0.2000")
    assert r["raw_facts"]["filing_date_estimated"] is True

    # Bank: Interest Income -> revenue, ebitda stays None
    inc_bnk = pd.DataFrame(
        {"Interest Income": [800_0000000], "Net Income": [150_0000000], "EBITDA": [999_0000000]},
        index=cols,
    ).T
    bnk_rows = parse_yfinance_statements(
        TEST_BNK,
        income_df=inc_bnk,
        balance_df=pd.DataFrame(),
        cashflow_df=pd.DataFrame(),
        is_bank=True,
    )
    assert len(bnk_rows) == 1
    assert bnk_rows[0]["revenue"] == Decimal("8000000000.00")
    assert bnk_rows[0]["ebitda"] is None
    assert bnk_rows[0]["raw_facts"]["taxonomy"] == "BANKING"


def test_ironclad_tier1_xbrl_never_overwritten_by_yfinance(isolated_af_db: str) -> None:
    xbrl_rec = FinancialRecord(
        symbol=TEST_IND,
        period_end=date(2026, 9, 30),
        is_consolidated=True,
        revenue=Decimal("99990000000.00"),
        pat=Decimal("12340000000.00"),
        ebitda=Decimal("22220000000.00"),
        total_assets=Decimal("500000000000.00"),
        debt_equity_ratio=Decimal("0.3500"),
        raw_facts={"taxonomy": "IND_AS"},
        source_file="TST_Q2FY27.xml",
        filing_available_at=datetime(2026, 11, 14, tzinfo=timezone.utc),
    )
    with psycopg.connect(isolated_af_db) as conn:
        upsert_record(conn, xbrl_rec)
        # Attempt fallback overwrite with bogus smaller revenue
        upsert_fallback_records(
            conn,
            [
                {
                    "symbol": TEST_IND,
                    "period_end": date(2026, 9, 30),
                    "is_consolidated": True,
                    "revenue": Decimal("11110000000.00"),
                    "pat": Decimal("2220000000.00"),
                    "ebitda": Decimal("3330000000.00"),
                    "total_assets": None,
                    "debt_equity_ratio": None,
                    "operating_cash_flow": Decimal("100.00"),
                    "free_cash_flow": Decimal("50.00"),
                    "total_debt": None,
                    "total_equity": None,
                    "raw_facts": {"provider": "yfinance"},
                    "source_file": "yfinance:TST.NS",
                    "filing_available_at": datetime(2026, 11, 14, tzinfo=timezone.utc),
                }
            ],
        )
        conn.commit()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT revenue, data_source, source_file FROM quarterly_financials "
                "WHERE symbol = %s AND period_end = %s",
                (TEST_IND, date(2026, 9, 30)),
            )
            rev, src, sfile = cur.fetchone()
    assert rev == Decimal("99990000000.00")
    assert src == "EXCHANGE_XBRL"
    assert sfile == "TST_Q2FY27.xml"


def test_bse_announcement_filter_pdf_magic_and_ingest_handoff(
    isolated_af_db: str,
    tmp_path: Path,
) -> None:
    assert classify_bse_announcement("Closure of Trading Window") is None
    assert classify_bse_announcement("Q3FY27 Earnings Call Transcript") == "CONCALL"
    assert classify_bse_announcement("Investor Presentation Dec 2026") == "PRESENTATION"
    assert classify_bse_announcement("Award of Order worth Rs 500 Cr") == "ORDER_WIN"

    # Reject non-PDF payload (HTML block page)
    class _FakeResp:
        def __init__(self, content: bytes, status_code: int = 200) -> None:
            self.content = content
            self.status_code = status_code

    bad_path = tmp_path / "bad.pdf"
    assert (
        download_and_validate_pdf(
            "https://example.com/bad.pdf",
            bad_path,
            http_get=lambda *a, **kw: _FakeResp(b"<html>Access Denied</html>"),
        )
        is None
    )
    assert not bad_path.exists()

    # Valid PDF handoff into concall_documents
    pdf_bytes = _build_minimal_pdf(
        ["FY27 guidance remains strong with expanding operating margin and robust order book."]
    )

    class _FakeBSE:
        def getScripCode(self, _sym: str) -> str:
            return "500325"

        def announcements(self, **_kw: object) -> dict:
            return {
                "Table": [
                    {
                        "HEADLINE": "Closure of Trading Window",
                        "ATTACHMENTNAME": "skip.pdf",
                        "NEWS_DT": "2026-12-20T10:00:00",
                    },
                    {
                        "HEADLINE": "Q3FY27 Earnings Call Transcript",
                        "ATTACHMENTNAME": "good.pdf",
                        "NEWS_DT": "2026-12-21T10:00:00",
                    },
                ]
            }

    res = fetch_bse_company_pdfs(
        TEST_IND,
        max_pdfs=2,
        concall_dir=tmp_path,
        db_dsn=isolated_af_db,
        bse_client=_FakeBSE(),
        http_get=lambda *a, **kw: _FakeResp(pdf_bytes),
        sleep_sec=0.0,
    )
    assert res["status"] == "OK"
    assert res["downloaded"] == 1
    assert res["ingested"] == 1
