"""Unit & integration tests for RiskCage, VIX regimes, sector caps, and 2026 NSE charges."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal

import psycopg
import pytest

from extensions.regime_guard import classify_vix_regime, get_current_regime
from extensions.risk_cage import DEFAULT_DB_DSN, RiskCage, estimate_nse_charges

TEST_PREFIX = "TSTRC"


@pytest.fixture()
def isolated_risk_db() -> str:
    dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM paper_positions WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",))
            cur.execute("DELETE FROM risk_events WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",))
            cur.execute(
                """
                UPDATE paper_portfolio_state
                SET starting_capital = 500000.00,
                    cash_balance = 500000.00,
                    daily_peak_equity = 500000.00,
                    kill_switch_active = FALSE,
                    kill_switch_reason = NULL,
                    kill_switch_at = NULL
                WHERE id = 1
                """
            )
        conn.commit()
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM paper_positions WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",)
                )
                cur.execute("DELETE FROM risk_events WHERE symbol LIKE %s", (f"{TEST_PREFIX}%",))
                cur.execute(
                    """
                    UPDATE paper_portfolio_state
                    SET starting_capital = 500000.00,
                        cash_balance = 500000.00,
                        daily_peak_equity = 500000.00,
                        kill_switch_active = FALSE,
                        kill_switch_reason = NULL,
                        kill_switch_at = NULL
                    WHERE id = 1
                    """
                )
            conn.commit()


def test_nse_fee_math_and_nearest_rupee_stt_rounding() -> None:
    # DELIVERY: 0.1% on both buy and sell, rounded to nearest rupee (half-up)
    # 100500 * 0.001 = 100.50 -> rounds half-up to 101.00
    buy = estimate_nse_charges(Decimal("100500.00"), "BUY", segment="DELIVERY")
    sell = estimate_nse_charges(Decimal("100499.00"), "SELL", segment="DELIVERY")
    assert buy.stt == Decimal("101.00")
    assert buy.stamp_duty == Decimal("15.08")
    assert sell.stt == Decimal("100.00")
    assert sell.stamp_duty == Decimal("0.00")

    # Standard 100,000 delivery check
    b100 = estimate_nse_charges(Decimal("100000.00"), "BUY", segment="DELIVERY")
    assert b100.slippage == Decimal("100.00")
    assert b100.stt == Decimal("100.00")
    assert b100.exchange_fee == Decimal("2.97")
    assert b100.sebi_fee == Decimal("0.10")
    assert b100.stamp_duty == Decimal("15.00")
    assert b100.gst == Decimal("0.55")
    assert b100.total_fees == Decimal("118.62")
    assert b100.total_charges == Decimal("218.62")

    # INTRADAY: 0.025% sell-side STT only
    id_buy = estimate_nse_charges(Decimal("100000.00"), "BUY", segment="INTRADAY")
    id_sell = estimate_nse_charges(Decimal("100000.00"), "SELL", segment="INTRADAY")
    assert id_buy.stt == Decimal("0.00")
    assert id_sell.stt == Decimal("25.00")

    # FUTURES: 0.05% sell-side STT only
    fut_buy = estimate_nse_charges(Decimal("100000.00"), "BUY", segment="FUTURES")
    fut_sell = estimate_nse_charges(Decimal("100000.00"), "SELL", segment="FUTURES")
    assert fut_buy.stt == Decimal("0.00")
    assert fut_sell.stt == Decimal("50.00")

    # OPTIONS: 0.15% sell-side STT only
    opt_buy = estimate_nse_charges(Decimal("100000.00"), "BUY", segment="OPTIONS")
    opt_sell = estimate_nse_charges(Decimal("100000.00"), "SELL", segment="OPTIONS")
    assert opt_buy.stt == Decimal("0.00")
    assert opt_sell.stt == Decimal("150.00")


def test_vix_regimes_and_fail_safe() -> None:
    calm = classify_vix_regime(Decimal("12.40"))
    assert calm.regime == "CALM"
    assert calm.risk_multiplier == Decimal("1.00")
    assert calm.min_rr == Decimal("1.50")
    assert calm.max_open_positions == 5

    elevated = classify_vix_regime(Decimal("18.00"))
    assert elevated.regime == "ELEVATED"
    assert elevated.risk_multiplier == Decimal("0.65")
    assert elevated.min_rr == Decimal("1.75")
    assert elevated.max_open_positions == 5

    stress = classify_vix_regime(Decimal("25.50"))
    assert stress.regime == "STRESS"
    assert stress.risk_multiplier == Decimal("0.35")
    assert stress.min_rr == Decimal("2.00")
    assert stress.max_open_positions == 3

    def _boom() -> Decimal:
        raise RuntimeError("Network down")

    fallback = get_current_regime(vix_fetcher=_boom, use_cache=False)
    assert fallback.regime == "ELEVATED"
    assert fallback.risk_multiplier == Decimal("0.65")
    assert fallback.source == "fail_safe"


def test_position_sizing_risk_and_allocation_caps(isolated_risk_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    cage = RiskCage(db_dsn=isolated_risk_db, regime_override=calm)

    dec = cage.evaluate(
        symbol=f"{TEST_PREFIX}SIZE1",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),  # R:R = 2.00
    )
    assert dec.approved is True
    assert dec.qty == 100
    assert dec.reward_to_risk == Decimal("2.00")
    assert dec.vix_regime == "CALM"

    # Tight stop where 1% risk gives qty=500, but 20% alloc caps qty at 100
    dec_alloc = cage.evaluate(
        symbol=f"{TEST_PREFIX}SIZE2",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("990.00"),
        target_price=Decimal("1020.00"),
    )
    assert dec_alloc.approved is True
    assert dec_alloc.qty == 100


def test_sector_count_cap_and_exposure_cap(isolated_risk_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    sector_map = {
        f"{TEST_PREFIX}IT1": "IT",
        f"{TEST_PREFIX}IT2": "IT",
        f"{TEST_PREFIX}IT3": "IT",
        f"{TEST_PREFIX}BK1": "BANKING",
        f"{TEST_PREFIX}BK2": "BANKING",
    }
    cage = RiskCage(db_dsn=isolated_risk_db, sector_map=sector_map, regime_override=calm)

    # Seed 2 OPEN IT positions -> 3rd IT trade must be rejected by count cap (max 2)
    with psycopg.connect(isolated_risk_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO paper_positions (
                    symbol, sector, side, qty, entry_price, stop_loss, target_price,
                    status, opened_at, entry_fees, thesis_snapshot
                ) VALUES
                (%s, 'IT', 'LONG', 10, 1000.00, 950.00, 1100.00, 'OPEN', %s, 20.00, '{}'::jsonb),
                (%s, 'IT', 'LONG', 10, 1000.00, 950.00, 1100.00, 'OPEN', %s, 20.00, '{}'::jsonb)
                """,
                (
                    f"{TEST_PREFIX}IT1",
                    datetime.now(timezone.utc),
                    f"{TEST_PREFIX}IT2",
                    datetime.now(timezone.utc),
                ),
            )
        conn.commit()

    dec_count = cage.evaluate(
        symbol=f"{TEST_PREFIX}IT3",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
    )
    assert dec_count.approved is False
    assert "Sector count cap" in dec_count.reason

    # Seed 1 OPEN BANKING position worth 120,000 (24% of 500k equity).
    # Adding 100,000 (20% alloc cap) -> 220,000 > 175,000 (35% cap) -> rejected!
    with psycopg.connect(isolated_risk_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO paper_positions (
                    symbol, sector, side, qty, entry_price, stop_loss, target_price,
                    status, opened_at, entry_fees, thesis_snapshot
                ) VALUES
                (
                    %s, 'BANKING', 'LONG', 120, 1000.00, 950.00, 1100.00,
                    'OPEN', %s, 20.00, '{}'::jsonb
                )
                """,
                (f"{TEST_PREFIX}BK1", datetime.now(timezone.utc)),
            )
        conn.commit()

    dec_exp = cage.evaluate(
        symbol=f"{TEST_PREFIX}BK2",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
    )
    assert dec_exp.approved is False
    assert "Sector exposure cap" in dec_exp.reason


def test_reward_to_risk_rejection(isolated_risk_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    cage = RiskCage(db_dsn=isolated_risk_db, regime_override=calm)
    dec = cage.evaluate(
        symbol=f"{TEST_PREFIX}RR",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("900.00"),
        target_price=Decimal("1100.00"),  # R:R = 1.00 < 1.50
    )
    assert dec.approved is False
    assert dec.reward_to_risk == Decimal("1.00")
    assert "Reward-to-Risk" in dec.reason


def test_duplicate_open_symbol_blocked(isolated_risk_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    sym = f"{TEST_PREFIX}DUP"
    with psycopg.connect(isolated_risk_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO paper_positions (
                    symbol, sector, side, qty, entry_price, stop_loss, target_price,
                    status, opened_at, entry_fees, thesis_snapshot
                )
                VALUES (
                    %s, 'UNKNOWN', 'LONG', 10, 1000.00, 950.00, 1100.00,
                    'OPEN', %s, 20.00, '{}'::jsonb
                )
                """,
                (sym, datetime.now(timezone.utc)),
            )
        conn.commit()

    cage = RiskCage(db_dsn=isolated_risk_db, regime_override=calm)
    dec = cage.evaluate(
        symbol=sym,
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
    )
    assert dec.approved is False
    assert "Duplicate OPEN position" in dec.reason


def test_kill_switch_latching_persistence_and_reset(isolated_risk_db: str) -> None:
    calm = classify_vix_regime(Decimal("12.00"))
    cage = RiskCage(db_dsn=isolated_risk_db, regime_override=calm)
    dec = cage.evaluate(
        symbol=f"{TEST_PREFIX}KS1",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        current_equity=Decimal("490000.00"),
    )
    assert dec.approved is False
    assert "drawdown" in dec.reason.lower()

    restarted_cage = RiskCage(db_dsn=isolated_risk_db, regime_override=calm)
    dec2 = restarted_cage.evaluate(
        symbol=f"{TEST_PREFIX}KS2",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        current_equity=Decimal("500000.00"),
    )
    assert dec2.approved is False
    assert "Kill switch active" in dec2.reason

    restarted_cage.reset_kill_switch()
    dec3 = restarted_cage.evaluate(
        symbol=f"{TEST_PREFIX}KS3",
        side="LONG",
        entry_price=Decimal("1000.00"),
        stop_loss=Decimal("950.00"),
        target_price=Decimal("1100.00"),
        current_equity=Decimal("500000.00"),
    )
    assert dec3.approved is True


def test_correlation_cap_and_portfolio_beta_cap() -> None:
    from datetime import date, timedelta

    from extensions.portfolio_risk import evaluate_portfolio_corr_and_beta

    dts = [date(2026, 9, 1) + timedelta(days=i) for i in range(45)]
    bench = {d: Decimal("0.01") if i % 2 == 0 else Decimal("-0.008") for i, d in enumerate(dts)}
    # Perfectly correlated series (> 0.75) -> MUST reject CORRELATION_CAP
    open_high = {d: v for d, v in bench.items()}
    cand_same = {d: v for d, v in bench.items()}
    code, reason, metrics = evaluate_portfolio_corr_and_beta(
        candidate_symbol="NBFC_NEW",
        candidate_notional=Decimal("100000.00"),
        open_positions=[("BANK_OPEN", 100, Decimal("1000.00"), "BANKING")],
        equity=Decimal("500000.00"),
        vix_regime="CALM",
        returns_by_symbol={"BANK_OPEN": open_high, "NBFC_NEW": cand_same},
        bench_returns=bench,
    )
    assert code == "CORRELATION_CAP"
    assert "CORRELATION_CAP" in reason
    assert Decimal(metrics["correlation"]) > Decimal("0.75")

    # Orthogonal series (low corr, low beta) -> MUST pass
    uncorr = {
        d: (Decimal("0.005") if (i // 2) % 2 == 0 else Decimal("-0.005"))
        for i, d in enumerate(dts)
    }
    code_ok, _r_ok, _m_ok = evaluate_portfolio_corr_and_beta(
        candidate_symbol="PHARMA_NEW",
        candidate_notional=Decimal("100000.00"),
        open_positions=[("BANK_OPEN", 100, Decimal("1000.00"), "BANKING")],
        equity=Decimal("500000.00"),
        vix_regime="CALM",
        returns_by_symbol={"BANK_OPEN": open_high, "PHARMA_NEW": uncorr},
        bench_returns=bench,
    )
    assert code_ok is None

    # High-beta portfolio (> 1.00 in ELEVATED regime) -> MUST reject PORTFOLIO_BETA_CAP
    high_beta = {d: v * Decimal("3.5") for d, v in uncorr.items()}
    high_beta_bench = {d: v for d, v in uncorr.items()}
    code_b, reason_b, _m_b = evaluate_portfolio_corr_and_beta(
        candidate_symbol="HI_BETA",
        candidate_notional=Decimal("200000.00"),
        open_positions=[],
        equity=Decimal("500000.00"),
        vix_regime="ELEVATED",
        returns_by_symbol={"HI_BETA": high_beta},
        bench_returns=high_beta_bench,
    )
    assert code_b == "PORTFOLIO_BETA_CAP"
    assert "PORTFOLIO_BETA_CAP" in reason_b


def test_evaluate_entry_gap_stop_breach_chase_and_degraded_rr() -> None:
    from extensions.risk_cage import evaluate_entry_gap

    # Normal within gap cap and healthy R:R
    ok, code, det = evaluate_entry_gap(
        Decimal("1000.00"),
        Decimal("950.00"),
        Decimal("1120.00"),
        Decimal("1005.00"),
        max_gap_chase_pct=Decimal("1.50"),
        min_rr=Decimal("1.50"),
    )
    assert ok is True
    assert code == "GAP_OK"
    assert det["gap_pct"] == "0.50"

    # Gap-down stop breach
    ok_sb, code_sb, det_sb = evaluate_entry_gap(
        Decimal("1000.00"),
        Decimal("950.00"),
        Decimal("1120.00"),
        Decimal("948.00"),
        min_rr=Decimal("1.50"),
    )
    assert ok_sb is False
    assert code_sb == "GAP_STOP_BREACHED"
    assert det_sb["live_rr"] == "0.00"

    # Gap-up chase > 1.50%
    ok_ch, code_ch, det_ch = evaluate_entry_gap(
        Decimal("1000.00"),
        Decimal("950.00"),
        Decimal("1200.00"),
        Decimal("1020.00"),
        max_gap_chase_pct=Decimal("1.50"),
        min_rr=Decimal("1.50"),
    )
    assert ok_ch is False
    assert code_ch == "GAP_CHASE_BLOCKED"
    assert det_ch["gap_pct"] == "2.00"

    # Within gap cap (1.20%) but degraded live R:R below ELEVATED min_rr (1.75)
    ok_rr, code_rr, det_rr = evaluate_entry_gap(
        Decimal("1000.00"),
        Decimal("950.00"),
        Decimal("1090.00"),
        Decimal("1012.00"),
        max_gap_chase_pct=Decimal("1.50"),
        min_rr=Decimal("1.75"),
    )
    assert ok_rr is False
    assert code_rr == "GAP_CHASE_BLOCKED"
    assert Decimal(det_rr["live_rr"]) < Decimal("1.75")


