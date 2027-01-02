"""Unit tests for Scrapling SSRF/block guards, infra wait helper, and XBRL priority."""

from __future__ import annotations

import os
import subprocess
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from extensions.auto_fundamentals import upsert_fallback_records
from extensions.scrapling_client import is_block_page, is_ssrf_safe_url

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:5433/secret",
        "http://localhost:8050/api/snapshot",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "file:///etc/passwd",
        "ftp://example.com/data",
    ],
)
def test_ssrf_guard_blocks_unsafe_urls(url: str) -> None:
    assert is_ssrf_safe_url(url) is False


@pytest.mark.parametrize(
    ("body", "status", "expected"),
    [
        ("<html>ok</html>", 403, True),
        ("<html>ok</html>", 429, True),
        ("<html>ok</html>", 401, True),
        ("", 200, True),
        ("Just a moment... Checking your browser", 200, True),
        ("Access Denied - Reference #18.abc", 200, True),
        ("<html><body>Valid financial table</body></html>", 200, False),
    ],
)
def test_is_block_page_detection(body: str, status: int, expected: bool) -> None:
    assert is_block_page(body, status_code=status) is expected


def test_wait_for_infra_script_syntax_is_valid() -> None:
    script = REPO_ROOT / "extensions" / "_wait_for_infra.sh"
    assert script.is_file()
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_exchange_api_fallback_never_overwrites_exchange_xbrl() -> None:
    test_db_dsn = os.environ["DB_DSN"]
    assert "market_intel_test" in test_db_dsn
    sym = "ZZTESTXBRL"
    p_end = date(2026, 9, 30)
    with psycopg.connect(test_db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM quarterly_financials WHERE symbol = %s", (sym,))
            cur.execute(
                """
                INSERT INTO quarterly_financials (
                    symbol, period_end, is_consolidated, revenue, pat,
                    data_source, raw_facts, source_file, filing_available_at
                )
                VALUES (%s, %s, TRUE, 1000.00, 100.00, 'EXCHANGE_XBRL', '{}'::jsonb,
                        'official.xml', %s)
                """,
                (sym, p_end, datetime(2026, 10, 20, tzinfo=timezone.utc)),
            )
        conn.commit()

        upsert_fallback_records(
            conn,
            [
                {
                    "symbol": sym,
                    "period_end": p_end,
                    "is_consolidated": True,
                    "revenue": Decimal("9999.00"),
                    "pat": Decimal("999.00"),
                    "ebitda": None,
                    "total_assets": None,
                    "debt_equity_ratio": None,
                    "operating_cash_flow": None,
                    "free_cash_flow": None,
                    "total_debt": None,
                    "total_equity": None,
                    "data_source": "EXCHANGE_API_FALLBACK",
                    "raw_facts": {"provider": "nse_integrated_api"},
                    "source_file": f"nse_api:{sym}",
                    "filing_available_at": datetime(2026, 11, 14, tzinfo=timezone.utc),
                }
            ],
        )
        conn.commit()

        with conn.cursor() as cur:
            cur.execute(
                "SELECT revenue, pat, data_source FROM quarterly_financials "
                "WHERE symbol = %s AND period_end = %s",
                (sym, p_end),
            )
            row = cur.fetchone()
            cur.execute("DELETE FROM quarterly_financials WHERE symbol = %s", (sym,))
        conn.commit()

    assert row == (Decimal("1000.00"), Decimal("100.00"), "EXCHANGE_XBRL")
