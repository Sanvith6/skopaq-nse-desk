"""Tests for Antigravity context packet generation and submit_analysis.py bridge."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from extensions.regime_guard import classify_vix_regime
from extensions.risk_cage import DEFAULT_DB_DSN
from extensions.run_daily_brief import (
    _compute_symbol_technicals,
    write_antigravity_context_packet,
)
from extensions.submit_analysis import submit_analysis_payload

TEST_PREFIX = "TSTAG"


@pytest.fixture()
def isolated_ag_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)

    def _cleanup() -> None:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM paper_proposals WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute("DELETE FROM risk_events WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",))
            conn.commit()

    _cleanup()
    try:
        yield dsn
    finally:
        _cleanup()


def test_context_packet_generation_without_llm_key(tmp_path: Path) -> None:
    packet_path = write_antigravity_context_packet(
        trade_date="2026-12-28",
        symbols=["RELIANCE"],
        financials_by_sym={"RELIANCE": {"quarters_returned": 0, "records": []}},
        catalysts_by_sym={"RELIANCE": {"count": 0, "items": []}},
        lessons_by_sym={"RELIANCE": {"symbol_lessons": [], "global_loss_lessons": []}},
        technicals_by_sym={"RELIANCE": {"ema_20": "1300.00", "atr_14": "25.00"}},
        vix_info={"regime": "CALM", "vix_value": "12.94"},
        reports_dir=tmp_path,
    )
    assert packet_path.exists()
    data = json.loads(packet_path.read_text(encoding="utf-8"))
    assert data["brain"] == "antigravity"
    assert data["vix_regime"]["regime"] == "CALM"
    assert "RELIANCE" in data["symbols"]


def test_submit_analysis_queues_valid_and_rejects_bad_rr(
    isolated_ag_db: str,
    tmp_path: Path,
) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    payload = {
        "trade_date": "2026-12-28",
        "proposals": [
            {
                "symbol": f"{TEST_PREFIX}OK",
                "side": "LONG",
                "proposed_entry": "1000.00",
                "stop_loss": "950.00",
                "target_price": "1100.00",  # R:R 2.00 -> APPROVED -> PENDING
                "conviction": "HIGH",
                "bull_case": "Clean breakout",
                "bear_case": "Macro risk",
                "citations": ["2026-09-30"],
            },
            {
                "symbol": f"{TEST_PREFIX}BAD",
                "side": "LONG",
                "proposed_entry": "1000.00",
                "stop_loss": "900.00",
                "target_price": "1050.00",  # R:R 0.50 -> REJECTED
                "conviction": "LOW",
                "bull_case": "Weak",
                "bear_case": "Poor R:R",
                "citations": [],
            },
        ],
    }

    res = submit_analysis_payload(
        payload,
        db_dsn=isolated_ag_db,
        regime_override=calm,
        reports_dir=tmp_path,
    )
    assert Path(res["brief_path"]).exists()
    by_sym = {o["symbol"]: o for o in res["outcomes"]}
    assert by_sym[f"{TEST_PREFIX}OK"]["status"] == "PENDING_APPROVAL"
    assert by_sym[f"{TEST_PREFIX}OK"]["proposal_id"] is not None
    assert by_sym[f"{TEST_PREFIX}BAD"]["status"] == "REJECTED_BY_RISKCAGE"


def test_symbol_technicals_include_adv_and_as_of_date() -> None:
    tech = _compute_symbol_technicals("RELIANCE", refresh_csv=False)
    if not tech.get("available"):
        pytest.skip("No local cached RELIANCE CSV present")
    assert Decimal(tech["adv_20d_inr"]) > 0
    assert Decimal(tech["adv_20d_crore"]) > 0
    assert tech["data_as_of_date"]
    assert len(tech["data_as_of_date"]) == 10
    assert tech["data_stale"] is False

