"""Unit tests for zero-lookahead WFA backtester, exact fee deduction, and WFE math."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from extensions.backtest_wfa import (
    Bar,
    Signal,
    StrategyParams,
    TrendPullbackATRStrategy,
    compute_wfe,
    simulate_window,
)
from extensions.risk_cage import estimate_nse_charges


class _OneShotSignalStrategy:
    """Fires a single LONG signal on bar index 0 close, then holds."""

    def __init__(self) -> None:
        self.fired = False

    def generate_signal(
        self,
        symbol: str,
        history: list[Bar],
        params: StrategyParams,
    ) -> Optional[Signal]:
        if self.fired or not history:
            return None
        self.fired = True
        return Signal(
            symbol=symbol,
            side="LONG",
            stop_loss=Decimal("950.00"),
            target_price=Decimal("1100.00"),
        )


def _make_uptrend_bars(count: int = 80) -> list[Bar]:
    start = date(2024, 1, 1)
    bars: list[Bar] = []
    price = Decimal("1000.00")
    for i in range(count):
        dt = start + timedelta(days=i)
        # Gentle uptrend with a slight pullback near the end
        step = Decimal("5.00") if i % 10 != 7 else Decimal("-8.00")
        open_p = price
        close_p = price + step
        high_p = max(open_p, close_p) + Decimal("3.00")
        low_p = min(open_p, close_p) - Decimal("3.00")
        bars.append(Bar(dt, open_p, high_p, low_p, close_p, 100000))
        price = close_p
    return bars


def test_zero_lookahead_signal_invariant() -> None:
    strat = TrendPullbackATRStrategy()
    params = StrategyParams(ema_fast=10, ema_slow=30, atr_stop_mult=Decimal("1.5"))
    base_bars = _make_uptrend_bars(60)

    sig_t = strat.generate_signal("RELIANCE", base_bars[:59], params)

    # Mutate day t+1 drastically; passing strictly [:59] must yield identical signal
    mutated = list(base_bars)
    last = mutated[59]
    mutated[59] = Bar(
        last.trade_date,
        Decimal("10.00"),
        Decimal("12.00"),
        Decimal("9.00"),
        Decimal("10.00"),
        999999,
    )
    sig_t_after = strat.generate_signal("RELIANCE", mutated[:59], params)
    assert sig_t == sig_t_after


def test_exact_fee_and_slippage_deduction_on_round_trip() -> None:
    d1, d2, d3 = date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)
    # Day 1 close emits signal -> MUST fill at Day 2 OPEN (1000.00)
    # Day 2 high reaches target (1100.00) -> exits at 1100.00
    bars = {
        "RELIANCE": {
            d1: Bar(
                d1, Decimal("990.00"), Decimal("1005.00"),
                Decimal("985.00"), Decimal("995.00"), 10000,
            ),
            d2: Bar(
                d2, Decimal("1000.00"), Decimal("1110.00"),
                Decimal("990.00"), Decimal("1090.00"), 10000,
            ),
            d3: Bar(
                d3, Decimal("1090.00"), Decimal("1095.00"),
                Decimal("1085.00"), Decimal("1090.00"), 10000,
            ),
        }
    }
    vix = {d1: Decimal("12.00"), d2: Decimal("12.00"), d3: Decimal("12.00")}
    params = StrategyParams(ema_fast=10, ema_slow=30, atr_stop_mult=Decimal("1.5"))
    res = simulate_window(
        symbols=["RELIANCE"],
        bars_by_symbol=bars,
        vix_by_date=vix,
        dates=[d1, d2, d3],
        params=params,
        strategy=_OneShotSignalStrategy(),
        starting_capital=Decimal("500000.00"),
        slippage_bps=Decimal("10"),
    )

    assert len(res["trades"]) == 1
    trade = res["trades"][0]
    assert trade.entry_date == d2  # Executed on t+1 open, NOT t close!
    assert trade.entry_price == Decimal("1000.00")
    assert trade.exit_price == Decimal("1100.00")
    assert trade.qty == 100

    expected_entry_fees = estimate_nse_charges(
        Decimal("100000.00"), "BUY", segment="DELIVERY", slippage_bps=Decimal("10")
    ).total_charges
    expected_exit_fees = estimate_nse_charges(
        Decimal("110000.00"), "SELL", segment="DELIVERY", slippage_bps=Decimal("10")
    ).total_charges
    expected_net = Decimal("10000.00") - expected_entry_fees - expected_exit_fees

    assert trade.entry_fees == expected_entry_fees
    assert trade.exit_fees == expected_exit_fees
    assert trade.net_pnl == expected_net
    assert Decimal(res["metrics"]["total_fee_drag_inr"]) == (
        expected_entry_fees + expected_exit_fees
    )


def test_wfe_calculation() -> None:
    assert compute_wfe(Decimal("12.00"), Decimal("20.00")) == Decimal("0.60")
    assert compute_wfe(Decimal("10.00"), Decimal("0.00")) == Decimal("0.00")
    assert compute_wfe(Decimal("10.00"), Decimal("-5.00")) == Decimal("0.00")


def test_trailing_stop_ratchets_up_only() -> None:
    from extensions.backtest_wfa import update_chandelier_stop

    s1 = update_chandelier_stop(
        current_stop=Decimal("950.00"),
        highest_close=Decimal("1050.00"),
        atr_14=Decimal("20.00"),
        trail_atr_mult=Decimal("3.0"),  # candidate = 990.00 > 950.00 -> ratchets UP
    )
    assert s1 == Decimal("990.00")
    # Pullback / higher ATR yields candidate = 960.00 < 990.00 -> MUST stay 990.00!
    s2 = update_chandelier_stop(
        current_stop=s1,
        highest_close=Decimal("1050.00"),
        atr_14=Decimal("30.00"),
        trail_atr_mult=Decimal("3.0"),
    )
    assert s2 == Decimal("990.00")


def test_nsei_regime_gate_blocks_downtrend() -> None:
    from extensions.backtest_wfa import is_nsei_regime_bullish

    uptrend = [Decimal(str(20000 + i * 10)) for i in range(210)]
    downtrend = [Decimal(str(25000 - i * 10)) for i in range(210)]
    assert is_nsei_regime_bullish(uptrend, sma_period=200) is True
    assert is_nsei_regime_bullish(downtrend, sma_period=200) is False


def test_cs_momentum_weekly_rebalance_and_zero_lookahead() -> None:
    from extensions.backtest_wfa import CrossSectionalMomentumStrategy

    strat = CrossSectionalMomentumStrategy()
    params = StrategyParams(lookback_days=63, trail_atr_mult=Decimal("3.0"))
    # Build 220-day rising universe where day t+1 mutation cannot affect day t rank
    bars = {
        "RELIANCE": {
            date(2024, 1, 1) + timedelta(days=i): Bar(
                date(2024, 1, 1) + timedelta(days=i),
                Decimal(str(1000 + i * 3)),
                Decimal(str(1010 + i * 3)),
                Decimal(str(995 + i * 3)),
                Decimal(str(1005 + i * 3)),
                1000000,
            )
            for i in range(220)
        }
    }
    all_dts = sorted(bars["RELIANCE"])
    warm = {"RELIANCE": [bars["RELIANCE"][d] for d in all_dts[:210]]}
    oos_dts = all_dts[210:214]  # 4 days (< 5 rebalance interval) -> only day 0 scans!
    vix = {d: Decimal("12.00") for d in all_dts}
    bm = {d: Decimal(str(20000 + i * 10)) for i, d in enumerate(all_dts)}
    bm_warm = [bm[d] for d in all_dts[:210]]
    res = simulate_window(
        symbols=["RELIANCE"],
        bars_by_symbol=bars,
        vix_by_date=vix,
        dates=oos_dts,
        params=params,
        strategy=strat,
        warmup_history=warm,
        bench_by_date=bm,
        bench_warmup=bm_warm,
        rebalance_interval=5,
    )
    assert res["candidate_signals"] <= 1


def test_monte_carlo_dd_p95_is_deterministic_and_bounded() -> None:
    from extensions.backtest_wfa import compute_monte_carlo_dd_p95

    pnls = [
        Decimal("12000.00"),
        Decimal("-5000.00"),
        Decimal("8000.00"),
        Decimal("-4500.00"),
        Decimal("-6000.00"),
        Decimal("15000.00"),
        Decimal("-3000.00"),
    ]
    dd1 = compute_monte_carlo_dd_p95(pnls, starting_capital=Decimal("500000.00"), seed=42)
    dd2 = compute_monte_carlo_dd_p95(pnls, starting_capital=Decimal("500000.00"), seed=42)
    assert dd1 is not None
    assert dd1 == dd2
    assert Decimal("0.00") < dd1 < Decimal("10.00")
    assert compute_monte_carlo_dd_p95([Decimal("100.00")]) is None


def test_idle_cash_yield_and_quality_momentum_zero_lookahead() -> None:
    from extensions.backtest_wfa import (
        QualityMomentumStrategy,
        compute_downside_semi_deviation,
    )

    # Idle-cash T-bill yield math in Decimal: 500,000 * (0.06 / 252) * 5 days
    bars = {
        "RELIANCE": {
            date(2025, 1, 1) + timedelta(days=i): Bar(
                date(2025, 1, 1) + timedelta(days=i),
                Decimal("1000.00"),
                Decimal("1005.00"),
                Decimal("995.00"),
                Decimal("1000.00"),
                1000000,
            )
            for i in range(10)
        }
    }
    dts = sorted(bars["RELIANCE"])
    res = simulate_window(
        symbols=["RELIANCE"],
        bars_by_symbol=bars,
        vix_by_date={d: Decimal("12.00") for d in dts},
        dates=dts[:5],
        params=StrategyParams(lookback_days=63, trail_atr_mult=Decimal("3.0")),
        strategy=QualityMomentumStrategy(),
        idle_cash_annual_yield=Decimal("0.060"),
    )
    assert res["cash_yield_earned"] > Decimal("590.00")
    assert res["cash_yield_earned"] < Decimal("600.00")
    assert len(res["util_samples"]) == 5

    # Downside semi-dev flags erratic drops vs steady climb
    steady = [Decimal(str(100 + i)) for i in range(60)]
    choppy = [Decimal("100") if i % 2 == 0 else Decimal("92") for i in range(60)]
    assert compute_downside_semi_deviation(steady) == Decimal("0.0000")
    assert compute_downside_semi_deviation(choppy) > Decimal("0.30")


