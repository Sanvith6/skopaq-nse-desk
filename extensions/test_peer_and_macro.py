"""Unit tests for Stage 2: Peer Comparison, Sector Rotation, Macro Radar & 8th MCP tool."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from fastmcp import Client

from extensions.data_mcp_server import mcp
from extensions.macro_sector_radar import classify_rotation_quadrant, tag_macro_impact
from extensions.peer_comparison import (
    compute_pe_vs_median_pct,
    decimal_median,
    load_peer_groups,
    resolve_peer_group,
)


def test_peer_groups_cover_at_least_15_clusters() -> None:
    groups = load_peer_groups()
    assert len(groups) >= 15
    assert "IT_SERVICES" in groups
    assert "TCS" in groups["IT_SERVICES"]
    assert "PRIVATE_BANKS" in groups
    assert "HDFCBANK" in groups["PRIVATE_BANKS"]


def test_decimal_median_and_pe_discount_math() -> None:
    med_odd = decimal_median([Decimal("30"), Decimal("20"), Decimal("25")])
    assert med_odd == Decimal("25.00")

    med_even = decimal_median([Decimal("20"), Decimal("30"), Decimal("24"), Decimal("26")])
    assert med_even == Decimal("25.00")

    assert decimal_median([]) is None

    # Discount vs peer median
    assert compute_pe_vs_median_pct(Decimal("22.50"), Decimal("25.00")) == Decimal("-10.00")
    # Premium vs peer median
    assert compute_pe_vs_median_pct(Decimal("27.50"), Decimal("25.00")) == Decimal("10.00")
    # Zero/None guard
    assert compute_pe_vs_median_pct(Decimal("20"), Decimal("0")) is None
    assert compute_pe_vs_median_pct(None, Decimal("25")) is None


def test_dynamic_peer_group_fallback() -> None:
    gname, peers = resolve_peer_group("TCS", allow_network=False)
    assert gname == "IT_SERVICES"
    assert peers[0] == "TCS"
    assert len(peers) >= 4

    # Unknown symbol in sector_map falls back cleanly via sector_map
    g_fb, peers_fb = resolve_peer_group(
        "MYNEWITCO",
        sector_map={"MYNEWITCO": "IT"},
        allow_network=False,
    )
    assert g_fb == "IT_SERVICES"
    assert peers_fb[0] == "MYNEWITCO"
    assert "TCS" in peers_fb

    # Completely unknown symbol never crashes
    g_unk, peers_unk = resolve_peer_group("ZZUNKNOWNCO", sector_map={}, allow_network=False)
    assert g_unk == "UNCLASSIFIED"
    assert peers_unk == ["ZZUNKNOWNCO"]


def test_all_four_sector_rotation_quadrants() -> None:
    assert classify_rotation_quadrant(Decimal("2.5"), Decimal("5.0")) == "LEADING"
    assert classify_rotation_quadrant(Decimal("1.5"), Decimal("-2.0")) == "IMPROVING"
    assert classify_rotation_quadrant(Decimal("-1.0"), Decimal("4.0")) == "WEAKENING"
    assert classify_rotation_quadrant(Decimal("-3.0"), Decimal("-6.0")) == "LAGGING"
    assert classify_rotation_quadrant(None, Decimal("2.0")) == "UNKNOWN"


def test_macro_impact_tailwind_and_headwind_tags() -> None:
    tag_fx, _ = tag_macro_impact("USD/INR", Decimal("1.50"))
    assert tag_fx == "EXPORTER_TAILWIND"

    tag_fx_dn, _ = tag_macro_impact("USD/INR", Decimal("-1.50"))
    assert tag_fx_dn == "RUPEE_STRENGTH"

    tag_oil_dn, _ = tag_macro_impact("Brent Crude", Decimal("-5.00"))
    assert tag_oil_dn == "DOMESTIC_TAILWIND"

    tag_oil_up, _ = tag_macro_impact("Brent Crude", Decimal("5.00"))
    assert tag_oil_up == "MARGIN_HEADWIND"

    tag_us10y, _ = tag_macro_impact("US 10Y Yield", Decimal("6.00"))
    assert tag_us10y == "FII_HEADWIND"

    tag_gold, _ = tag_macro_impact("Gold", Decimal("4.00"))
    assert tag_gold == "RISK_OFF_HEDGE"


def test_compare_peers_registered_as_8th_mcp_tool() -> None:
    async def _list() -> set[str]:
        async with Client(mcp) as client:
            return {t.name for t in await client.list_tools()}

    tools = asyncio.run(_list())
    assert "compare_peers" in tools
    assert len(tools) == 8
