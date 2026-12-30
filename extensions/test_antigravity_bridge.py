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
    DEFAULT_WATCHLIST,
    _compute_symbol_technicals,
    write_antigravity_context_packet,
)
from extensions.run_daily_brief import main as brief_main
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


def test_default_brief_writes_full_watchlist_and_single_symbol_uses_suffix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import extensions.run_daily_brief as rdb
    from extensions.regime_guard import classify_vix_regime

    expected_syms = [s.strip() for s in DEFAULT_WATCHLIST.split(",")]
    monkeypatch.setattr(rdb, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(
        rdb,
        "get_verified_financials",
        lambda sym, quarters=4: {"symbol": sym, "quarters_returned": 0, "records": []},
    )
    monkeypatch.setattr(
        rdb,
        "get_fresh_catalysts",
        lambda sym, max_age_hours=72, limit=10: {"symbol": sym, "count": 0, "items": []},
    )
    monkeypatch.setattr(
        rdb,
        "get_past_lessons",
        lambda sym, limit=5: {"symbol": sym, "symbol_lessons": [], "global_loss_lessons": []},
    )
    monkeypatch.setattr(
        rdb,
        "_compute_symbol_technicals",
        lambda sym, refresh_csv=True: {
            "available": True,
            "last_close": "1000.00",
            "atr_14": "20.00",
            "adv_20d_inr": "500000000.00",
            "adv_20d_crore": "50.00",
            "data_as_of_date": "2026-12-29",
            "momentum_score_63d": "0.5000",
        },
    )
    monkeypatch.setattr(
        rdb,
        "_compute_nsei_regime_status",
        lambda refresh_csv=True: {
            "available": True,
            "last_close": "25300.00",
            "bullish_sma200": True,
        },
    )
    monkeypatch.setattr(
        rdb,
        "build_stock_scorecard",
        lambda sym, **kw: {"symbol": sym, "overall_grade": "NO_DATA", "xbrl": {}, "valuation": {}},
    )
    monkeypatch.setattr(rdb, "get_current_regime", lambda: classify_vix_regime(Decimal("13.10")))
    delivered: list[str] = []
    monkeypatch.setattr(rdb, "_deliver", lambda msg: delivered.append(msg))

    rc_full = brief_main(["--brain", "antigravity", "--skip-crawl", "--universe", "watchlist5"])
    assert rc_full == 0
    full_files = list(tmp_path.glob("context_packet_????-??-??.json"))
    assert len(full_files) == 1
    full_pkt = json.loads(full_files[0].read_text(encoding="utf-8"))
    assert list(full_pkt["symbols"].keys()) == expected_syms
    assert len(full_pkt["symbols"]) == 5
    for sym in expected_syms:
        assert full_pkt["symbols"][sym]["scorecard"]["symbol"] == sym
    assert "5 symbols" in delivered[-1]

    # Single-symbol override must write to *_TCS.json and leave full packet untouched
    rc_single = brief_main(["--brain", "antigravity", "--skip-crawl", "--symbol", "TCS"])
    assert rc_single == 0
    single_files = list(tmp_path.glob("context_packet_????-??-??_TCS.json"))
    assert len(single_files) == 1
    single_pkt = json.loads(single_files[0].read_text(encoding="utf-8"))
    assert list(single_pkt["symbols"].keys()) == ["TCS"]
    assert len(json.loads(full_files[0].read_text(encoding="utf-8"))["symbols"]) == 5


def test_completed_nse_day_cutoff_and_csv_sanitizer() -> None:
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    import pandas as pd

    from extensions.backtest_wfa import most_recent_completed_nse_day, sanitize_ohlcv_df

    ist = ZoneInfo("Asia/Kolkata")
    # Tuesday 2026-12-29 at 11:00 IST -> must return Monday 2026-12-28
    assert most_recent_completed_nse_day(datetime(2026, 12, 29, 11, 0, tzinfo=ist)) == date(
        2026, 12, 28
    )
    # Tuesday 2026-12-29 at 16:15 IST -> must return Tuesday 2026-12-29
    assert most_recent_completed_nse_day(datetime(2026, 12, 29, 16, 15, tzinfo=ist)) == date(
        2026, 12, 29
    )

    df = pd.DataFrame(
        {
            "Open": [100.0, 101.0, 102.0, 103.0],
            "High": [101.0, 102.0, 103.0, 104.0],
            "Low": [99.0, 100.0, 101.0, 102.0],
            "Close": [100.5, float("nan"), 0.0, 103.5],
            "Volume": [1000, 1000, 1000, 1000],
        },
        index=pd.to_datetime(
            ["2026-12-28", "2026-12-28", "2026-12-28", "2026-12-29"]
        ),
    )
    cleaned = sanitize_ohlcv_df(df, date(2026, 12, 28))
    assert len(cleaned) == 1
    assert cleaned["Close"].iloc[0] == 100.5


def test_nifty50_sector_coverage_and_universe_breadth() -> None:
    from extensions.run_daily_brief import compute_universe_breadth
    from extensions.universe import NIFTY50_SECTOR_MAP, NIFTY50_SYMBOLS

    assert len(NIFTY50_SYMBOLS) == 50
    sector_map_path = Path(__file__).resolve().parent / "sector_map.json"
    smap = json.loads(sector_map_path.read_text(encoding="utf-8"))
    for sym in NIFTY50_SYMBOLS:
        assert sym in smap, f"Missing {sym} in sector_map.json"
        assert smap[sym] == NIFTY50_SECTOR_MAP[sym]

    tech_map = {
        "HDFCBANK": {
            "available": True,
            "above_sma50": True,
            "above_sma200": True,
            "momentum_score_63d": "0.9000",
        },
        "ICICIBANK": {
            "available": True,
            "above_sma50": True,
            "above_sma200": False,
            "momentum_score_63d": "0.7000",
        },
        "TCS": {
            "available": True,
            "above_sma50": False,
            "above_sma200": False,
            "momentum_score_63d": "0.1000",
        },
    }
    breadth = compute_universe_breadth(
        tech_map,
        sector_map=smap,
        universe_name="nifty50",
        shortlisted_count=2,
        earnings_warn_count=1,
    )
    assert breadth["available_symbols"] == 3
    assert breadth["pct_above_sma50"] == "66.67"
    assert breadth["pct_above_sma200"] == "33.33"
    assert breadth["top_sectors_by_momentum"][0]["sector"] == "BANKING"
    assert breadth["top_sectors_by_momentum"][0]["avg_momentum"] == "0.8000"
    assert breadth["earnings_within_15d_count"] == 1




