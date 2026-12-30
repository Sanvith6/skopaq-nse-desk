"""Tests for forensic research_company.py, /api/research/{symbol}, and 7th MCP tool."""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from fastmcp import Client

from extensions.dashboard import app
from extensions.data_mcp_server import mcp
from extensions.research_company import (
    compute_relative_strength,
    evaluate_cashflow_quality,
    validate_symbol,
)


def test_cashflow_quality_paper_profit_risk_and_banking_exemption() -> None:
    bad = evaluate_cashflow_quality(
        sector="IT",
        ocf_cr=Decimal("40.00"),
        pat_cr=Decimal("100.00"),
    )
    assert bad["status"] == "RED (PAPER_PROFIT_RISK)"
    assert bad["grade"] == "RED"
    assert bad["ocf_to_pat_ratio"] == "0.40"

    good = evaluate_cashflow_quality(
        sector="IT",
        ocf_cr=Decimal("95.00"),
        pat_cr=Decimal("100.00"),
    )
    assert good["status"] == "GREEN"

    bnk = evaluate_cashflow_quality(
        sector="BANKING",
        ocf_cr=Decimal("10.00"),
        pat_cr=Decimal("100.00"),
    )
    assert bnk["status"] == "N/A (BANKING)"
    assert bnk["grade"] == "NO_DATA"


def test_relative_strength_vs_nsei_decimal_math() -> None:
    base = date(2026, 6, 1)
    stock = [(base + timedelta(days=i), Decimal("100") + Decimal(i)) for i in range(130)]
    bench = [(base + timedelta(days=i), Decimal("1000") + Decimal(i * 5)) for i in range(130)]
    rs = compute_relative_strength(stock, bench)
    assert rs["rs_63d_pct"] is not None
    assert rs["rs_126d_pct"] is not None
    # Stock grew faster in % terms than bench -> positive RS
    assert Decimal(rs["rs_63d_pct"]) > Decimal("0")


def test_research_endpoint_symbol_regex_sanitization() -> None:
    assert validate_symbol("m&m") == "M&M"
    assert validate_symbol("bajaj-auto") == "BAJAJ-AUTO"
    with pytest.raises(ValueError):
        validate_symbol("DROP TABLE;")

    client = TestClient(app)
    resp = client.get("/api/research/BAD%20SYM!")
    assert resp.status_code == 400


def test_mcp_exposes_seventh_tool_research_any_company() -> None:
    async def _list() -> set[str]:
        async with Client(mcp) as c:
            return {t.name for t in await c.list_tools()}

    tools = asyncio.run(_list())
    assert "research_any_company" in tools
    assert len(tools) == 7
    assert json.dumps(sorted(tools))
