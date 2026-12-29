"""Pytest database isolation guard for extensions/.

Ensures ALL PostgreSQL integration tests execute against an isolated database
(`market_intel_test`), NEVER mutating the live `market_intel` database.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

LIVE_DB_NAME = "market_intel"
DEFAULT_TEST_DB_NAME = "market_intel_test"
BASE_DSN = os.environ.get(
    "DB_DSN",
    "postgresql://trader:trader_dev_password@localhost:5433/market_intel",
)
SCHEMA_SQL_PATH = Path(__file__).resolve().parent / "schema.sql"


def _replace_db_name(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


def _extract_db_name(dsn: str) -> str:
    return urlparse(dsn).path.lstrip("/").split("?", 1)[0]


def _resolve_test_dsn() -> str:
    explicit = os.environ.get("SKOPAQ_TEST_DB_DSN", "").strip()
    if explicit:
        return explicit
    return _replace_db_name(BASE_DSN, DEFAULT_TEST_DB_NAME)


TEST_DB_DSN = _resolve_test_dsn()


def _ensure_test_db_exists(test_dsn: str) -> None:
    db_name = _extract_db_name(test_dsn)
    if db_name == LIVE_DB_NAME:
        raise RuntimeError(
            "SAFETY ABORT: pytest DB_DSN points to live database 'market_intel'. "
            "Use 'market_intel_test' (or set SKOPAQ_TEST_DB_DSN)."
        )
    admin_dsn = _replace_db_name(test_dsn, "postgres")
    try:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,))
                if cur.fetchone() is None:
                    cur.execute(f'CREATE DATABASE "{db_name}"')
    except psycopg.OperationalError:
        # Pure unit tests may run without Postgres running; integration tests will fail clearly.
        return

    schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    with psycopg.connect(test_dsn, autocommit=True, connect_timeout=3) as conn:
        with conn.cursor() as cur:
            cur.execute(schema_sql)


# Configure BEFORE test modules import DEFAULT_DB_DSN-bound defaults
if _extract_db_name(TEST_DB_DSN) == LIVE_DB_NAME:
    raise RuntimeError(
        "SAFETY ABORT: Refusing to run extensions/ pytest suite against live 'market_intel'."
    )

os.environ["DB_DSN"] = TEST_DB_DSN
os.environ["DATABASE_URL"] = TEST_DB_DSN
_ensure_test_db_exists(TEST_DB_DSN)


def pytest_configure(config: pytest.Config) -> None:  # noqa: ARG001
    """Re-verify isolation and patch cached DEFAULT_DB_DSN values if already imported."""
    if _extract_db_name(os.environ.get("DB_DSN", "")) == LIVE_DB_NAME:
        raise RuntimeError("SAFETY ABORT: DB_DSN reverted to live 'market_intel'!")
    for mod_name in (
        "extensions.risk_cage",
        "extensions.paper_ledger",
        "extensions.data_mcp_server",
        "extensions.catalyst_worker",
        "extensions.approval_cli",
        "extensions.heartbeats",
        "extensions.shadow_broker",
        "extensions.sebi_compliance_guard",
        "extensions.watchdog",
        "extensions.weekly_attribution",
        "extensions.drift_monitor",
        "extensions.graduation_gate",
    ):
        mod = __import__(mod_name, fromlist=["*"])
        if hasattr(mod, "DEFAULT_DB_DSN"):
            mod.DEFAULT_DB_DSN = TEST_DB_DSN
