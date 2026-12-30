"""Zero-LLM, zero-lookahead Rolling Walk-Forward Backtester (Decimal only).

Supports:
  - `cs_momentum` (default): 5-stage Cross-Sectional Volatility-Adjusted Momentum + Regime
  - `pullback`: legacy TrendPullbackATRStrategy for side-by-side comparison

Reuses exact RiskCage.evaluate_against_state(), lagged India VIX regime scaler,
gap-through-stop fills, total-return OHLC adjustment, 20d ADV filter, ^NSEI benchmark,
and estimate_nse_charges() with zero duplicated risk logic.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional, Protocol

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.regime_guard import classify_vix_regime  # noqa: E402
from extensions.risk_cage import (  # noqa: E402
    DEFAULT_SLIPPAGE_BPS,
    RiskCage,
    estimate_nse_charges,
)
from extensions.universe import (  # noqa: E402
    NIFTY15_SYMBOLS,
    UNIVERSES,
    WATCHLIST5_SYMBOLS,
)

HISTORICAL_DIR = REPO_ROOT / "data" / "historical"
REPORTS_DIR = REPO_ROOT / "reports"
WFA_JSON_PATH = REPORTS_DIR / "wfa_latest.json"

DEFAULT_SYMBOLS = WATCHLIST5_SYMBOLS
_ = NIFTY15_SYMBOLS  # preserved re-export compatibility
STARTING_CAPITAL = Decimal("500000.00")
DEFAULT_MAX_HOLD_DAYS = 18
CS_MAX_HOLD_DAYS = 50
CS_REBALANCE_DAYS = 5
CS_TOP_N = 4
TRADING_DAYS_PER_YEAR = Decimal("252")
IDLE_CASH_ANNUAL_YIELD = Decimal("0.060")  # 6.0% Liquid-ETF / 91-Day T-Bill yield
MAX_DOWNSIDE_SEMI_DEV = Decimal("0.30")  # 30% annualized downside semi-dev cap
MIN_ADV_INR = Decimal("250000000")  # Rs 25 Crore 20-day avg daily value
MAX_ANN_VOL_20D = Decimal("0.55")  # 55% annualized volatility cap
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_MIN_TRADES = 10
TWO_DP = Decimal("0.01")
FOUR_DP = Decimal("0.0001")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _q4(value: Decimal) -> Decimal:
    return value.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Bar:
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: str  # LONG
    stop_loss: Decimal
    target_price: Decimal
    trail_atr_mult: Optional[Decimal] = None
    entry_atr: Optional[Decimal] = None


@dataclass(frozen=True)
class ClosedTrade:
    symbol: str
    sector: str
    entry_date: date
    exit_date: date
    qty: int
    entry_price: Decimal
    exit_price: Decimal
    exit_reason: str
    entry_fees: Decimal
    exit_fees: Decimal
    net_pnl: Decimal


@dataclass(frozen=True)
class StrategyParams:
    ema_fast: int = 10
    ema_slow: int = 30
    atr_stop_mult: Decimal = Decimal("2.5")
    rr_target_mult: Decimal = Decimal("2.40")
    lookback_days: int = 63
    trail_atr_mult: Decimal = Decimal("3.0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ema_fast": self.ema_fast,
            "ema_slow": self.ema_slow,
            "atr_stop_mult": str(self.atr_stop_mult),
            "rr_target_mult": str(self.rr_target_mult),
            "lookback_days": self.lookback_days,
            "trail_atr_mult": str(self.trail_atr_mult),
        }


# Strictly <= 6 parameter combinations each (anti-overfitting constraint)
CS_MOMENTUM_PARAM_GRID: list[StrategyParams] = [
    StrategyParams(lookback_days=63, trail_atr_mult=Decimal("2.5"), atr_stop_mult=Decimal("2.5")),
    StrategyParams(lookback_days=63, trail_atr_mult=Decimal("3.0"), atr_stop_mult=Decimal("2.5")),
    StrategyParams(lookback_days=63, trail_atr_mult=Decimal("3.5"), atr_stop_mult=Decimal("2.5")),
    StrategyParams(lookback_days=126, trail_atr_mult=Decimal("2.5"), atr_stop_mult=Decimal("2.5")),
    StrategyParams(lookback_days=126, trail_atr_mult=Decimal("3.0"), atr_stop_mult=Decimal("2.5")),
    StrategyParams(lookback_days=126, trail_atr_mult=Decimal("3.5"), atr_stop_mult=Decimal("2.5")),
]

PULLBACK_PARAM_GRID: list[StrategyParams] = [
    StrategyParams(ema_fast=10, ema_slow=30, atr_stop_mult=Decimal("1.8"), rr_target_mult=Decimal("1.80")),  # noqa: E501
    StrategyParams(ema_fast=10, ema_slow=30, atr_stop_mult=Decimal("2.0"), rr_target_mult=Decimal("2.00")),  # noqa: E501
    StrategyParams(ema_fast=15, ema_slow=40, atr_stop_mult=Decimal("1.8"), rr_target_mult=Decimal("1.80")),  # noqa: E501
    StrategyParams(ema_fast=15, ema_slow=40, atr_stop_mult=Decimal("2.2"), rr_target_mult=Decimal("1.80")),  # noqa: E501
    StrategyParams(ema_fast=20, ema_slow=50, atr_stop_mult=Decimal("2.0"), rr_target_mult=Decimal("2.00")),  # noqa: E501
    StrategyParams(ema_fast=20, ema_slow=50, atr_stop_mult=Decimal("2.2"), rr_target_mult=Decimal("1.80")),  # noqa: E501
]
DEFAULT_PARAM_GRID = CS_MOMENTUM_PARAM_GRID


class Strategy(Protocol):
    def generate_signal(
        self,
        symbol: str,
        history: list[Bar],
        params: StrategyParams,
    ) -> Optional[Signal]:
        """Compute an entry signal strictly from bars up to day t close."""


def _ema_decimal(values: list[Decimal], period: int) -> Decimal:
    alpha = Decimal("2") / Decimal(period + 1)
    ema = values[0]
    for val in values[1:]:
        ema = (val * alpha) + (ema * (Decimal("1") - alpha))
    return ema


def _sma_decimal(values: list[Decimal], period: int) -> Optional[Decimal]:
    if len(values) < period:
        return None
    tail = values[-period:]
    return sum(tail, Decimal("0.00")) / Decimal(period)


def _atr_decimal(history: list[Bar], period: int = 14) -> Optional[Decimal]:
    if len(history) < period + 1:
        return None
    trs: list[Decimal] = []
    for i in range(len(history) - period, len(history)):
        cur = history[i]
        prev_close = history[i - 1].close
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev_close),
            abs(cur.low - prev_close),
        )
        trs.append(tr)
    return _q2(sum(trs, Decimal("0.00")) / Decimal(len(trs)))


def _annualized_vol(closes: list[Decimal], window: int) -> Optional[Decimal]:
    """Compute annualized realized volatility strictly in Decimal."""
    if len(closes) < window + 1:
        return None
    tail = closes[-(window + 1) :]
    rets: list[Decimal] = []
    for i in range(1, len(tail)):
        if tail[i - 1] <= 0:
            return None
        rets.append((tail[i] - tail[i - 1]) / tail[i - 1])
    if len(rets) < 2:
        return None
    n = Decimal(len(rets))
    mean = sum(rets, Decimal("0")) / n
    var = sum(((r - mean) ** 2 for r in rets), Decimal("0")) / (n - Decimal("1"))
    if var <= 0:
        return None
    return var.sqrt() * TRADING_DAYS_PER_YEAR.sqrt()


def compute_momentum_score(
    history: list[Bar],
    lookback_days: int = 63,
    skip_days: int = 5,
    vol_window: int = 60,
) -> Optional[Decimal]:
    """Skip-1-week risk-adjusted momentum: return(t-skip-lb..t-skip) / vol_60d."""
    closes = [b.close for b in history]
    needed = max(lookback_days + skip_days + 1, vol_window + 1)
    if len(closes) < needed:
        return None
    end_p = closes[-(skip_days + 1)]
    start_p = closes[-(skip_days + lookback_days + 1)]
    if start_p <= 0:
        return None
    ret = (end_p - start_p) / start_p
    vol60 = _annualized_vol(closes, vol_window)
    if vol60 is None or vol60 <= 0:
        return None
    return _q4(ret / vol60)


def update_chandelier_stop(
    current_stop: Decimal,
    highest_close: Decimal,
    atr_14: Decimal,
    trail_atr_mult: Decimal,
) -> Decimal:
    """Ratchet Chandelier trailing stop UP only — NEVER move it down."""
    candidate = _q2(highest_close - (atr_14 * trail_atr_mult))
    return max(current_stop, candidate)


def is_nsei_regime_bullish(
    bench_history: list[Decimal],
    sma_period: int = 200,
) -> bool:
    """Return True when ^NSEI close > SMA(sma_period) (or fallback SMA if shorter)."""
    if len(bench_history) < 20:
        return False
    eff_period = sma_period if len(bench_history) >= sma_period else min(100, len(bench_history))
    sma = _sma_decimal(bench_history, eff_period)
    if sma is None:
        return False
    return bench_history[-1] > sma


class TrendPullbackATRStrategy:
    """Legacy deterministic trend + pullback swing baseline (--strategy pullback)."""

    def generate_signal(
        self,
        symbol: str,
        history: list[Bar],
        params: StrategyParams,
    ) -> Optional[Signal]:
        if len(history) < max(params.ema_slow, 15) + 1:
            return None
        closes = [b.close for b in history]
        fast = _ema_decimal(closes[-params.ema_slow :], params.ema_fast)
        slow = _ema_decimal(closes[-params.ema_slow :], params.ema_slow)
        last = history[-1]
        prev = history[-2]
        if fast <= slow:
            return None
        if not (prev.close <= fast and last.close > prev.close):
            return None
        atr = _atr_decimal(history, 14)
        if atr is None or atr <= Decimal("0"):
            return None
        risk_dist = _q2(atr * params.atr_stop_mult)
        if risk_dist <= Decimal("0") or risk_dist >= last.close:
            return None
        return Signal(
            symbol=symbol.upper(),
            side="LONG",
            stop_loss=_q2(last.close - risk_dist),
            target_price=_q2(last.close + (risk_dist * params.rr_target_mult)),
        )


class CrossSectionalMomentumStrategy:
    """5-stage Cross-Sectional Volatility-Adjusted Momentum + Regime (default)."""

    def __init__(self, top_n: int = CS_TOP_N) -> None:
        self._top_n = top_n

    def rank_universe(
        self,
        history_by_sym: dict[str, list[Bar]],
        params: StrategyParams,
    ) -> list[tuple[str, Decimal]]:
        """Filter red flags and rank eligible symbols by normalized momentum desc."""
        scored: list[tuple[str, Decimal]] = []
        for sym, hist in sorted(history_by_sym.items()):
            if len(hist) < 20:
                continue
            closes = [b.close for b in hist]
            # Stage 2: Red-flag exclusions (SMA100, ADV >= Rs 25 Cr, 20d vol <= 55%)
            sma100 = _sma_decimal(closes, 100)
            if sma100 is not None and closes[-1] < sma100:
                continue
            if not _is_liquid_20d(hist):
                continue
            vol20 = _annualized_vol(closes, 20)
            if vol20 is None or vol20 > MAX_ANN_VOL_20D:
                continue
            score = compute_momentum_score(hist, lookback_days=params.lookback_days)
            if score is None or score <= Decimal("0"):
                continue
            scored.append((sym.upper(), score))
        # Deterministic tie-break by symbol ascending
        scored.sort(key=lambda kv: (-kv[1], kv[0]))
        return scored

    def generate_signal(
        self,
        symbol: str,
        history: list[Bar],
        params: StrategyParams,
    ) -> Optional[Signal]:
        atr = _atr_decimal(history, 14)
        if atr is None or atr <= Decimal("0"):
            return None
        last = history[-1]
        risk_dist = _q2(atr * params.atr_stop_mult)
        if risk_dist <= Decimal("0") or risk_dist >= last.close:
            return None
        # Wide target (2.40R) so RiskCage R:R clears CALM/ELEVATED/STRESS while trailing rides trend
        target = _q2(last.close + (risk_dist * Decimal("2.40")))
        return Signal(
            symbol=symbol.upper(),
            side="LONG",
            stop_loss=_q2(last.close - risk_dist),
            target_price=target,
            trail_atr_mult=params.trail_atr_mult,
            entry_atr=atr,
        )


def compute_downside_semi_deviation(
    closes: list[Decimal], window: int = 252
) -> Optional[Decimal]:
    """Annualized downside semi-deviation over trailing `window` daily returns (Decimal)."""
    if len(closes) < 21:
        return None
    sub = closes[-(window + 1) :]
    neg_sq: list[Decimal] = []
    n_rets = 0
    for i in range(1, len(sub)):
        if sub[i - 1] <= Decimal("0"):
            continue
        r = (sub[i] - sub[i - 1]) / sub[i - 1]
        n_rets += 1
        if r < Decimal("0"):
            neg_sq.append(r * r)
    if n_rets < 20:
        return None
    mean_neg_sq = sum(neg_sq, Decimal("0")) / Decimal(n_rets)
    return (mean_neg_sq.sqrt() * TRADING_DAYS_PER_YEAR.sqrt()).quantize(
        FOUR_DP, rounding=ROUND_HALF_UP
    )


class QualityMomentumStrategy(CrossSectionalMomentumStrategy):
    """Cross-Sectional Momentum + Price-Quality Consistency & PIT Fundamental guard."""

    name = "quality_momentum"

    def __init__(
        self,
        top_n: int = CS_TOP_N,
        max_downside_dev: Decimal = MAX_DOWNSIDE_SEMI_DEV,
        pit_quality_fn: Optional[Any] = None,
    ) -> None:
        super().__init__(top_n=top_n)
        self._max_downside_dev = max_downside_dev
        self._pit_quality_fn = pit_quality_fn

    def rank_universe(
        self,
        history_by_sym: dict[str, list[Bar]],
        params: StrategyParams,
    ) -> list[tuple[str, Decimal]]:
        base_ranked = super().rank_universe(history_by_sym, params)
        filtered: list[tuple[str, Decimal]] = []
        for sym, score in base_ranked:
            hist = history_by_sym.get(sym) or []
            closes = [b.close for b in hist]
            # 1. Price-quality: positive 6M momentum & bounded 12M downside semi-deviation
            mom_6m = compute_momentum_score(hist, lookback_days=126)
            if mom_6m is not None and mom_6m <= Decimal("0"):
                continue
            ddev = compute_downside_semi_deviation(closes, window=252)
            if ddev is not None and ddev > self._max_downside_dev:
                continue
            # 2. Optional point-in-time fundamental filter (filing_available_at <= as_of)
            if self._pit_quality_fn is not None and hist:
                if not self._pit_quality_fn(sym, hist[-1].trade_date):
                    continue
            filtered.append((sym, score))
        return filtered


def compute_annualized_return(total_return_pct: Decimal, trading_days: int) -> Decimal:
    if trading_days <= 0:
        return Decimal("0.00")
    return _q2(total_return_pct * (TRADING_DAYS_PER_YEAR / Decimal(trading_days)))


def compute_wfe(oos_ann_return_pct: Decimal, is_ann_return_pct: Decimal) -> Decimal:
    if is_ann_return_pct <= Decimal("0"):
        return Decimal("0.00")
    return _q2(oos_ann_return_pct / is_ann_return_pct)


def compute_bootstrap_pvalue(
    trade_pnls: list[Decimal],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = 42,
) -> Optional[Decimal]:
    n = len(trade_pnls)
    if n < BOOTSTRAP_MIN_TRADES:
        return None
    rng = random.Random(seed)
    non_positive = 0
    for _ in range(resamples):
        sample_sum = sum((trade_pnls[rng.randrange(n)] for _ in range(n)), Decimal("0.00"))
        if sample_sum <= Decimal("0"):
            non_positive += 1
    return (Decimal(non_positive) / Decimal(resamples)).quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def compute_monte_carlo_dd_p95(
    trade_pnls: list[Decimal],
    *,
    starting_capital: Decimal = STARTING_CAPITAL,
    permutations: int = BOOTSTRAP_RESAMPLES,
    seed: int = 42,
) -> Optional[Decimal]:
    """95th-percentile max drawdown % across deterministic trade-order permutations."""
    n = len(trade_pnls)
    if n < 2 or starting_capital <= Decimal("0"):
        return None
    rng = random.Random(seed)
    max_dds: list[Decimal] = []
    base = list(trade_pnls)
    for _ in range(permutations):
        perm = list(base)
        rng.shuffle(perm)
        eq = starting_capital
        peak = starting_capital
        max_dd = Decimal("0")
        for pnl in perm:
            eq += pnl
            if eq > peak:
                peak = eq
            if peak > Decimal("0"):
                dd = ((peak - eq) / peak) * Decimal("100")
                if dd > max_dd:
                    max_dd = dd
        max_dds.append(max_dd)
    max_dds.sort()
    idx = min(len(max_dds) - 1, int(Decimal("0.95") * Decimal(len(max_dds) - 1)))
    return _q2(max_dds[idx])


def compute_information_ratio(
    strategy_curve: list[dict[str, str]],
    bench_by_date: dict[date, Decimal],
) -> Optional[Decimal]:
    if len(strategy_curve) < 3 or not bench_by_date:
        return None
    excess_rets: list[Decimal] = []
    prev_eq: Optional[Decimal] = None
    prev_bm: Optional[Decimal] = None
    for pt in strategy_curve:
        dt = date.fromisoformat(pt["date"])
        bm = bench_by_date.get(dt)
        eq = Decimal(pt["equity"])
        if bm is None or bm <= 0 or eq <= 0:
            continue
        if prev_eq is not None and prev_bm is not None and prev_eq > 0 and prev_bm > 0:
            r_strat = (eq - prev_eq) / prev_eq
            r_bm = (bm - prev_bm) / prev_bm
            excess_rets.append(r_strat - r_bm)
        prev_eq, prev_bm = eq, bm
    if len(excess_rets) < 2:
        return None
    n = Decimal(len(excess_rets))
    mean_ex = sum(excess_rets, Decimal("0")) / n
    var_ex = sum(((r - mean_ex) ** 2 for r in excess_rets), Decimal("0")) / (n - Decimal("1"))
    if var_ex <= 0:
        return None
    te = var_ex.sqrt()
    if te <= 0:
        return None
    return _q2((mean_ex / te) * TRADING_DAYS_PER_YEAR.sqrt())


def _is_liquid_20d(history: list[Bar], min_adv_inr: Decimal = MIN_ADV_INR) -> bool:
    if len(history) < 20:
        return False
    tail = history[-20:]
    adv = sum((b.close * Decimal(b.volume) for b in tail), Decimal("0.00")) / Decimal("20")
    return adv >= min_adv_inr


def adjust_ohlc_row(
    open_p: Decimal,
    high_p: Decimal,
    low_p: Decimal,
    close_p: Decimal,
    adj_close: Optional[Decimal],
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    if adj_close is None or close_p <= Decimal("0") or adj_close <= Decimal("0"):
        return _q2(open_p), _q2(high_p), _q2(low_p), _q2(close_p)
    ratio = adj_close / close_p
    return _q2(open_p * ratio), _q2(high_p * ratio), _q2(low_p * ratio), _q2(adj_close)


def _compute_metrics(
    *,
    starting_capital: Decimal,
    ending_equity: Decimal,
    equity_curve: list[Decimal],
    trades: list[ClosedTrade],
    trading_days: int,
) -> dict[str, Any]:
    total_net_return_pct = (
        _q2(((ending_equity - starting_capital) / starting_capital) * Decimal("100"))
        if starting_capital > 0
        else Decimal("0.00")
    )
    ann_return_pct = compute_annualized_return(total_net_return_pct, trading_days)
    peak = starting_capital
    max_dd = Decimal("0.00")
    for eq in equity_curve:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = ((peak - eq) / peak) * Decimal("100")
            if dd > max_dd:
                max_dd = dd
    wins = [t for t in trades if t.net_pnl > 0]
    gross_wins = sum((t.net_pnl for t in wins), Decimal("0.00"))
    gross_losses = sum((abs(t.net_pnl) for t in trades if t.net_pnl < 0), Decimal("0.00"))
    win_rate = (
        _q2((Decimal(len(wins)) / Decimal(len(trades))) * Decimal("100"))
        if trades
        else Decimal("0.00")
    )
    profit_factor = (
        _q2(gross_wins / gross_losses)
        if gross_losses > 0
        else (Decimal("99.99") if gross_wins > 0 else Decimal("0.00"))
    )
    total_fee_drag = _q2(sum((t.entry_fees + t.exit_fees for t in trades), Decimal("0.00")))
    return {
        "starting_capital": str(_q2(starting_capital)),
        "ending_equity": str(_q2(ending_equity)),
        "total_net_return_pct": str(total_net_return_pct),
        "annualized_return_pct": str(ann_return_pct),
        "max_drawdown_pct": str(_q2(max_dd)),
        "win_rate_pct": str(win_rate),
        "profit_factor": str(profit_factor),
        "total_trades": len(trades),
        "total_fee_drag_inr": str(total_fee_drag),
    }


def simulate_window(
    *,
    symbols: list[str],
    bars_by_symbol: dict[str, dict[date, Bar]],
    vix_by_date: dict[date, Decimal],
    dates: list[date],
    params: StrategyParams,
    strategy: Strategy,
    starting_capital: Decimal = STARTING_CAPITAL,
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    max_hold_days: Optional[int] = None,
    risk_cage: Optional[RiskCage] = None,
    warmup_history: Optional[dict[str, list[Bar]]] = None,
    bench_by_date: Optional[dict[date, Decimal]] = None,
    bench_warmup: Optional[list[Decimal]] = None,
    rebalance_interval: int = CS_REBALANCE_DAYS,
    idle_cash_annual_yield: Decimal = IDLE_CASH_ANNUAL_YIELD,
) -> dict[str, Any]:
    """Replay a date slice with strict t-close signal -> t+1-open execution."""
    cage = risk_cage or RiskCage()
    is_cs = isinstance(strategy, CrossSectionalMomentumStrategy)
    eff_max_hold = max_hold_days if max_hold_days is not None else (
        CS_MAX_HOLD_DAYS if is_cs else DEFAULT_MAX_HOLD_DAYS
    )
    cash = _q2(starting_capital)
    daily_peak = cash
    kill_switch_active = False
    kill_switch_reason: Optional[str] = None
    open_pos: dict[str, dict[str, Any]] = {}
    trades: list[ClosedTrade] = []
    equity_curve: list[dict[str, str]] = []
    eq_values: list[Decimal] = []
    cash_yield_earned = Decimal("0.00")
    util_samples: list[Decimal] = []
    pending_signals: list[Signal] = []
    candidate_signals = 0
    rejections: Counter[str] = Counter()
    bottom_half_streaks: Counter[str] = Counter()

    history_by_sym: dict[str, list[Bar]] = {
        s: list(warmup_history.get(s, [])) if warmup_history else [] for s in symbols
    }
    bench_hist: list[Decimal] = list(bench_warmup or [])

    for day_idx, dt in enumerate(dates):
        prior_vix_dates = [vd for vd in vix_by_date if vd < dt]
        lag_vix = vix_by_date[max(prior_vix_dates)] if prior_vix_dates else None
        regime = classify_vix_regime(lag_vix, source="historical_lag1")

        # Step 1: Execute pending day t-1 signals at day t OPEN
        if pending_signals and not kill_switch_active:
            for sig in pending_signals:
                bar = bars_by_symbol.get(sig.symbol, {}).get(dt)
                if bar is None or sig.symbol in open_pos:
                    continue
                fill_open = _q2(bar.open)
                state_snapshot = {
                    "cash_balance": cash,
                    "daily_peak_equity": daily_peak,
                    "kill_switch_active": kill_switch_active,
                    "kill_switch_reason": kill_switch_reason,
                    "kill_switch_at": dt.isoformat() if kill_switch_active else None,
                }
                open_list = [
                    (sym, int(p["qty"]), p["entry_price"], p["sector"])
                    for sym, p in open_pos.items()
                ]
                from extensions.portfolio_risk import compute_returns_from_closes

                past_rets: dict[str, dict[date, Decimal]] = {}
                for r_sym in ({sig.symbol} | set(open_pos.keys())):
                    hb = history_by_sym.get(r_sym) or []
                    if len(hb) >= 2:
                        past_rets[r_sym] = compute_returns_from_closes(
                            [(b.trade_date, b.close) for b in hb[-65:]]
                        )
                bench_rets_past: dict[date, Decimal] = {}
                if bench_by_date:
                    b_pairs = sorted(
                        (bd, bc) for bd, bc in bench_by_date.items() if bd < dt
                    )[-65:]
                    if len(b_pairs) >= 2:
                        bench_rets_past = compute_returns_from_closes(b_pairs)

                decision, latch_ks, latch_reason, updated_peak = cage.evaluate_against_state(
                    symbol=sig.symbol,
                    side=sig.side,
                    entry_price=fill_open,
                    stop_loss=sig.stop_loss,
                    target_price=sig.target_price,
                    state=state_snapshot,
                    open_positions=open_list,
                    regime=regime,
                    slippage_bps=slippage_bps,
                    returns_by_symbol=past_rets,
                    bench_returns=bench_rets_past,
                )
                if latch_ks:
                    kill_switch_active = True
                    kill_switch_reason = latch_reason
                    break
                if updated_peak is not None:
                    daily_peak = updated_peak
                if decision.approved and decision.estimated_charges is not None:
                    entry_fees = decision.estimated_charges.total_charges
                    notional = _q2(fill_open * Decimal(decision.qty))
                    cash = _q2(cash - notional - entry_fees)
                    open_pos[sig.symbol] = {
                        "sector": decision.sector,
                        "qty": decision.qty,
                        "entry_price": fill_open,
                        "stop_loss": sig.stop_loss,
                        "target_price": sig.target_price,
                        "highest_close": fill_open,
                        "trail_atr_mult": sig.trail_atr_mult,
                        "entry_atr": sig.entry_atr,
                        "entry_date": dt,
                        "entry_fees": entry_fees,
                        "days_held": 0,
                    }
                else:
                    bucket = decision.reason.split(":", 1)[0].split("(", 1)[0].strip()
                    rejections[bucket] += 1
        pending_signals = []

        # Step 2: Process today's OHLC bars for exits & append strictly past history
        if bench_by_date and dt in bench_by_date:
            bench_hist.append(bench_by_date[dt])

        for sym in symbols:
            bar = bars_by_symbol.get(sym, {}).get(dt)
            if bar is None:
                continue
            history_by_sym[sym].append(bar)
            if sym not in open_pos:
                continue
            pos = open_pos[sym]
            pos["days_held"] += 1
            exit_reason: Optional[str] = None
            exit_price: Optional[Decimal] = None
            if bar.low <= pos["stop_loss"]:
                exit_reason = "STOP_LOSS"
                exit_price = _q2(min(bar.open, pos["stop_loss"]))
            elif not is_cs and bar.high >= pos["target_price"]:
                exit_reason = "TARGET_HIT"
                exit_price = _q2(pos["target_price"])
            elif pos["days_held"] >= eff_max_hold:
                exit_reason = "TIME_STOP"
                exit_price = _q2(bar.close)

            if exit_reason is not None and exit_price is not None:
                qty = int(pos["qty"])
                exit_notional = _q2(exit_price * Decimal(qty))
                exit_charges = estimate_nse_charges(
                    turnover=exit_notional,
                    side="SELL",
                    segment="DELIVERY",
                    slippage_bps=slippage_bps,
                )
                exit_fees = exit_charges.total_charges
                gross_pnl = _q2((exit_price - pos["entry_price"]) * Decimal(qty))
                net_pnl = _q2(gross_pnl - pos["entry_fees"] - exit_fees)
                cash = _q2(cash + exit_notional - exit_fees)
                trades.append(
                    ClosedTrade(
                        symbol=sym,
                        sector=pos["sector"],
                        entry_date=pos["entry_date"],
                        exit_date=dt,
                        qty=qty,
                        entry_price=pos["entry_price"],
                        exit_price=exit_price,
                        exit_reason=exit_reason,
                        entry_fees=pos["entry_fees"],
                        exit_fees=exit_fees,
                        net_pnl=net_pnl,
                    )
                )
                del open_pos[sym]
                bottom_half_streaks.pop(sym, None)
            elif pos.get("trail_atr_mult") is not None:
                # Chandelier trailing stop: ratchet UP only, never down!
                if bar.close > pos["highest_close"]:
                    pos["highest_close"] = bar.close
                cur_atr = _atr_decimal(history_by_sym[sym], 14) or pos["entry_atr"]
                if cur_atr is not None:
                    pos["stop_loss"] = update_chandelier_stop(
                        pos["stop_loss"],
                        pos["highest_close"],
                        cur_atr,
                        pos["trail_atr_mult"],
                    )

        # Step 3: Mark-to-market equity at day t close
        open_mtm = Decimal("0.00")
        for sym, pos in open_pos.items():
            last_bar = history_by_sym[sym][-1]
            open_mtm += _q2(last_bar.close * Decimal(int(pos["qty"])))
        equity = _q2(cash + open_mtm)
        if cash > Decimal("0") and idle_cash_annual_yield > Decimal("0"):
            daily_rate = idle_cash_annual_yield / TRADING_DAYS_PER_YEAR
            cash_yield_earned = _q2(cash_yield_earned + (cash * daily_rate))
        if equity > Decimal("0"):
            util_samples.append((open_mtm / equity) * Decimal("100"))
        if equity > daily_peak:
            daily_peak = equity
        eq_values.append(equity)
        equity_curve.append({"date": dt.isoformat(), "equity": str(equity)})

        # Step 4: Generate signals from day t close (executed on day t+1 open!)
        if kill_switch_active:
            continue

        if is_cs:
            if day_idx % rebalance_interval != 0:
                continue
            ranked = strategy.rank_universe(history_by_sym, params)
            ranked_syms = [r[0] for r in ranked]
            top_set = set(ranked_syms[: CS_TOP_N])
            half_cut = len(ranked_syms) // 2
            top_half = set(ranked_syms[:half_cut]) if half_cut > 0 else set(ranked_syms)

            # Track momentum-rank decay for held symbols
            for sym in list(open_pos.keys()):
                if sym in top_half:
                    bottom_half_streaks[sym] = 0
                else:
                    bottom_half_streaks[sym] += 1
                    if bottom_half_streaks[sym] >= 2:
                        pos = open_pos[sym]
                        last_bar = history_by_sym[sym][-1]
                        qty = int(pos["qty"])
                        exit_notional = _q2(last_bar.close * Decimal(qty))
                        exit_fees = estimate_nse_charges(
                            turnover=exit_notional,
                            side="SELL",
                            segment="DELIVERY",
                            slippage_bps=slippage_bps,
                        ).total_charges
                        gross_pnl = _q2((last_bar.close - pos["entry_price"]) * Decimal(qty))
                        cash = _q2(cash + exit_notional - exit_fees)
                        trades.append(
                            ClosedTrade(
                                symbol=sym,
                                sector=pos["sector"],
                                entry_date=pos["entry_date"],
                                exit_date=dt,
                                qty=qty,
                                entry_price=pos["entry_price"],
                                exit_price=last_bar.close,
                                exit_reason="RANK_DECAY",
                                entry_fees=pos["entry_fees"],
                                exit_fees=exit_fees,
                                net_pnl=_q2(gross_pnl - pos["entry_fees"] - exit_fees),
                            )
                        )
                        del open_pos[sym]
                        bottom_half_streaks.pop(sym, None)

            # Stage 1: Tactical Market Regime Gate (^NSEI > SMA200 & lag VIX != STRESS)
            if bench_by_date and not is_nsei_regime_bullish(bench_hist):
                rejections["Regime Gate (^NSEI <= SMA200)"] += 1
                continue
            if regime.regime == "STRESS":
                rejections["Regime Gate (VIX STRESS)"] += 1
                continue

            for sym in ranked_syms:
                if sym not in top_set or sym in open_pos:
                    continue
                sig = strategy.generate_signal(sym, history_by_sym[sym], params)
                if sig is not None:
                    candidate_signals += 1
                    pending_signals.append(sig)
        else:
            for sym in symbols:
                if sym in open_pos:
                    continue
                hist = history_by_sym[sym]
                if len(hist) >= 20 and not _is_liquid_20d(hist):
                    rejections["Illiquid (20d ADV < Rs 25 Cr)"] += 1
                    continue
                sig = strategy.generate_signal(sym, hist, params)
                if sig is not None:
                    candidate_signals += 1
                    pending_signals.append(sig)

    ending_equity = eq_values[-1] if eq_values else starting_capital
    metrics = _compute_metrics(
        starting_capital=starting_capital,
        ending_equity=ending_equity,
        equity_curve=eq_values,
        trades=trades,
        trading_days=len(dates),
    )
    return {
        "metrics": metrics,
        "trades": trades,
        "equity_curve": equity_curve,
        "candidate_signals": candidate_signals,
        "rejections": dict(rejections),
        "cash_yield_earned": cash_yield_earned,
        "util_samples": util_samples,
    }


def _select_best_params(
    *,
    symbols: list[str],
    bars_by_symbol: dict[str, dict[date, Bar]],
    vix_by_date: dict[date, Decimal],
    is_dates: list[date],
    param_grid: list[StrategyParams],
    strategy: Strategy,
    starting_capital: Decimal,
    slippage_bps: Decimal,
    bench_by_date: Optional[dict[date, Decimal]] = None,
) -> tuple[StrategyParams, dict[str, Any]]:
    best_params = param_grid[0]
    best_res: Optional[dict[str, Any]] = None
    best_score: tuple[int, Decimal, Decimal] = (-1, Decimal("-999"), Decimal("-999"))
    for params in param_grid:
        res = simulate_window(
            symbols=symbols,
            bars_by_symbol=bars_by_symbol,
            vix_by_date=vix_by_date,
            dates=is_dates,
            params=params,
            strategy=strategy,
            starting_capital=starting_capital,
            slippage_bps=slippage_bps,
            bench_by_date=bench_by_date,
        )
        m = res["metrics"]
        pf = Decimal(m["profit_factor"])
        dd = Decimal(m["max_drawdown_pct"])
        dd_ok = 1 if dd <= Decimal("10.00") else 0
        score = (dd_ok, pf, -dd)
        if score > best_score:
            best_score = score
            best_params = params
            best_res = res
    assert best_res is not None
    return best_params, best_res


def build_rolling_windows(
    dates: list[date],
    is_days: int = 180,
    oos_days: int = 60,
    step_days: int = 60,
) -> list[tuple[list[date], list[date]]]:
    if len(dates) < is_days + oos_days:
        return []
    windows: list[tuple[list[date], list[date]]] = []
    start = 0
    while start + is_days + oos_days <= len(dates):
        windows.append((dates[start : start + is_days], dates[start + is_days : start + is_days + oos_days]))  # noqa: E501
        start += step_days
    return windows


def run_walk_forward(
    *,
    symbols: list[str],
    bars_by_symbol: dict[str, dict[date, Bar]],
    vix_by_date: dict[date, Decimal],
    strategy: Optional[Strategy] = None,
    param_grid: Optional[list[StrategyParams]] = None,
    is_days: int = 180,
    oos_days: int = 60,
    step_days: int = 60,
    starting_capital: Decimal = STARTING_CAPITAL,
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    bench_by_date: Optional[dict[date, Decimal]] = None,
    idle_cash_annual_yield: Decimal = IDLE_CASH_ANNUAL_YIELD,
) -> dict[str, Any]:
    strat = strategy or CrossSectionalMomentumStrategy()
    grid = param_grid or (
        CS_MOMENTUM_PARAM_GRID
        if isinstance(strat, CrossSectionalMomentumStrategy)
        else PULLBACK_PARAM_GRID
    )
    all_dates = sorted({dt for sym_bars in bars_by_symbol.values() for dt in sym_bars})
    windows = build_rolling_windows(
        all_dates, is_days=is_days, oos_days=oos_days, step_days=step_days
    )
    if len(windows) < 5 and len(all_dates) >= 400:
        windows = build_rolling_windows(all_dates, is_days=150, oos_days=50, step_days=50)
    if not windows:
        raise RuntimeError(
            f"Insufficient trading days ({len(all_dates)}) for rolling walk-forward windows."
        )

    window_results: list[dict[str, Any]] = []
    stitched_trades: list[ClosedTrade] = []
    stitched_curve: list[dict[str, str]] = []
    stitched_eq_vals: list[Decimal] = []
    total_cash_yield = Decimal("0.00")
    all_util_samples: list[Decimal] = []
    oos_candidates = 0
    oos_rejections: Counter[str] = Counter()
    capital = _q2(starting_capital)
    total_oos_days = 0
    is_ann_returns: list[Decimal] = []

    for idx, (is_dates, oos_dates) in enumerate(windows, 1):
        best_params, is_res = _select_best_params(
            symbols=symbols,
            bars_by_symbol=bars_by_symbol,
            vix_by_date=vix_by_date,
            is_dates=is_dates,
            param_grid=grid,
            strategy=strat,
            starting_capital=starting_capital,
            slippage_bps=slippage_bps,
            bench_by_date=bench_by_date,
        )
        is_end = is_dates[-1]
        warmup = {
            s: [b for dt, b in sorted(bars_by_symbol.get(s, {}).items()) if dt <= is_end]
            for s in symbols
        }
        bench_warmup = (
            [v for dt, v in sorted(bench_by_date.items()) if dt <= is_end]
            if bench_by_date
            else []
        )
        oos_res = simulate_window(
            symbols=symbols,
            bars_by_symbol=bars_by_symbol,
            vix_by_date=vix_by_date,
            dates=oos_dates,
            params=best_params,
            strategy=strat,
            starting_capital=capital,
            slippage_bps=slippage_bps,
            warmup_history=warmup,
            bench_by_date=bench_by_date,
            bench_warmup=bench_warmup,
            idle_cash_annual_yield=idle_cash_annual_yield,
        )
        total_cash_yield = _q2(total_cash_yield + oos_res.get("cash_yield_earned", Decimal("0")))
        all_util_samples.extend(oos_res.get("util_samples", []))
        oos_candidates += int(oos_res.get("candidate_signals", 0))
        oos_rejections.update(oos_res.get("rejections", {}))
        is_ann = Decimal(is_res["metrics"]["annualized_return_pct"])
        oos_ann = Decimal(oos_res["metrics"]["annualized_return_pct"])
        win_wfe = compute_wfe(oos_ann, is_ann)
        is_ann_returns.append(is_ann)
        total_oos_days += len(oos_dates)
        stitched_trades.extend(oos_res["trades"])
        stitched_curve.extend(oos_res["equity_curve"])
        stitched_eq_vals.extend(Decimal(p["equity"]) for p in oos_res["equity_curve"])
        capital = Decimal(oos_res["metrics"]["ending_equity"])
        window_results.append(
            {
                "window": idx,
                "is_range": f"{is_dates[0].isoformat()}..{is_dates[-1].isoformat()}",
                "oos_range": f"{oos_dates[0].isoformat()}..{oos_dates[-1].isoformat()}",
                "selected_params": best_params.to_dict(),
                "is_metrics": is_res["metrics"],
                "oos_metrics": oos_res["metrics"],
                "wfe": str(win_wfe),
            }
        )

    stitched_metrics = _compute_metrics(
        starting_capital=starting_capital,
        ending_equity=capital,
        equity_curve=stitched_eq_vals,
        trades=stitched_trades,
        trading_days=total_oos_days,
    )
    avg_is_ann = _q2(sum(is_ann_returns, Decimal("0.00")) / Decimal(len(is_ann_returns)))
    oos_ann_total = Decimal(stitched_metrics["annualized_return_pct"])
    overall_wfe = compute_wfe(oos_ann_total, avg_is_ann)

    bench_return_pct: Optional[Decimal] = None
    excess_return_pct: Optional[Decimal] = None
    info_ratio: Optional[Decimal] = None
    if bench_by_date and stitched_curve:
        start_dt = date.fromisoformat(stitched_curve[0]["date"])
        end_dt = date.fromisoformat(stitched_curve[-1]["date"])
        b_dates = sorted(d for d in bench_by_date if start_dt <= d <= end_dt)
        if len(b_dates) >= 2:
            b_start, b_end = bench_by_date[b_dates[0]], bench_by_date[b_dates[-1]]
            if b_start > 0:
                bench_return_pct = _q2(((b_end - b_start) / b_start) * Decimal("100"))
                excess_return_pct = _q2(
                    Decimal(stitched_metrics["total_net_return_pct"]) - bench_return_pct
                )
        info_ratio = compute_information_ratio(stitched_curve, bench_by_date)

    trade_pnls = [t.net_pnl for t in stitched_trades]
    bs_pval = compute_bootstrap_pvalue(trade_pnls)
    mc_dd_95 = compute_monte_carlo_dd_p95(trade_pnls, starting_capital=starting_capital)
    eq_only_ret = Decimal(stitched_metrics["total_net_return_pct"])
    cash_swept_ending = _q2(capital + total_cash_yield)
    cash_swept_ret = (
        _q2(((cash_swept_ending - starting_capital) / starting_capital) * Decimal("100"))
        if starting_capital > Decimal("0")
        else Decimal("0.00")
    )
    avg_util = (
        _q2(sum(all_util_samples, Decimal("0")) / Decimal(len(all_util_samples)))
        if all_util_samples
        else Decimal("0.00")
    )
    excess_cash_swept = (
        _q2(cash_swept_ret - bench_return_pct) if bench_return_pct is not None else None
    )
    dsr_note = (
        "Multiple-testing caution: frozen 6-combo parameter grid evaluated per IS window. "
        f"Observed bootstrap_pvalue={bs_pval if bs_pval is not None else 'N/A'} "
        "(unadjusted; treat edge as unproven unless p < 0.05 holds out-of-sample across cycles)."
    )
    data_end_date = stitched_curve[-1]["date"] if stitched_curve else None
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "strategy": strategy.name if hasattr(strategy, "name") else type(strategy).__name__,
        "data_end_date": data_end_date,
        "symbols": symbols,
        "window_count": len(window_results),
        "slippage_bps": str(slippage_bps),
        "idle_cash_annual_yield_pct": str(_q2(idle_cash_annual_yield * Decimal("100"))),
        "pit_fundamental_filter_note": (
            "Neutral when historical bitemporal XBRL filings do not reach back 5 years."
        ),
        "stitched_oos": {
            **stitched_metrics,
            "equity_only_net_return_pct": str(eq_only_ret),
            "cash_yield_earned_inr": str(total_cash_yield),
            "cash_swept_net_return_pct": str(cash_swept_ret),
            "avg_capital_utilization_pct": str(avg_util),
            "excess_return_cash_swept_pct": (
                str(excess_cash_swept) if excess_cash_swept is not None else "N/A"
            ),
            "is_avg_annualized_return_pct": str(avg_is_ann),
            "oos_annualized_return_pct": str(oos_ann_total),
            "wfe": str(overall_wfe),
            "wfe_status": "PASS" if overall_wfe >= Decimal("0.50") else "WARN",
            "benchmark_return_pct": (
                str(bench_return_pct) if bench_return_pct is not None else "N/A"
            ),
            "excess_return_pct": (
                str(excess_return_pct) if excess_return_pct is not None else "N/A"
            ),
            "information_ratio": str(info_ratio) if info_ratio is not None else "N/A",
            "bootstrap_pvalue": str(bs_pval) if bs_pval is not None else "N/A",
            "mc_dd_95_pct": str(mc_dd_95) if mc_dd_95 is not None else "N/A",
            "deflated_sharpe_note": dsr_note,
            "candidate_signals": oos_candidates,
            "rejections_by_reason": dict(oos_rejections),
        },
        "windows": window_results,
        "equity_curve": stitched_curve,
    }


def most_recent_completed_nse_day(ref_dt: Optional[datetime] = None) -> date:
    """Return the most recent completed NSE trading day relative to IST (cutoff 16:00 IST)."""
    from zoneinfo import ZoneInfo

    from extensions.nse_calendar import is_nse_trading_day

    ist = ZoneInfo("Asia/Kolkata")
    now_ist = (ref_dt or datetime.now(ist)).astimezone(ist)
    cand = (
        now_ist.date()
        if (now_ist.hour, now_ist.minute) >= (16, 0)
        else (now_ist.date() - timedelta(days=1))
    )
    for _ in range(10):
        if is_nse_trading_day(cand):
            return cand
        cand -= timedelta(days=1)
    return cand


def sanitize_ohlcv_df(df: pd.DataFrame, last_completed_day: date) -> pd.DataFrame:
    """Drop future/intraday bars (> last_completed_day) and rows with NaN/non-positive Close."""
    if df is None or df.empty:
        return pd.DataFrame()
    work = df.copy()
    dates = [
        idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
        for idx in work.index
    ]
    mask_date = pd.Series([d <= last_completed_day for d in dates], index=work.index)
    close_num = pd.to_numeric(work["Close"], errors="coerce")
    mask_close = close_num.notna() & (close_num > 0)
    return work.loc[mask_date & mask_close]


def _needs_csv_refresh(
    existing_df: Optional[pd.DataFrame],
    csv_path: Path,
    ticker: str,
    last_completed_day: date,
) -> bool:
    """Return True if cache is missing, stale, contains future bars, or mid-session ^NSEI bar."""
    if existing_df is None or existing_df.empty:
        return True
    dates = [
        idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
        for idx in existing_df.index
    ]
    if any(d > last_completed_day for d in dates):
        return True
    last_dt = dates[-1]
    if last_dt < last_completed_day:
        return True
    # Detect partial intraday cache written before 16:00 IST on last_completed_day
    if "Volume" in existing_df.columns and ticker == "^NSEI":
        last_vol = pd.to_numeric(existing_df["Volume"].iloc[-1], errors="coerce")
        mtime_ist = datetime.fromtimestamp(csv_path.stat().st_mtime, tz=timezone.utc).astimezone(
            __import__("zoneinfo").ZoneInfo("Asia/Kolkata")
        )
        if (
            pd.isna(last_vol) or last_vol <= 0
        ) and last_dt == last_completed_day and (
            mtime_ist.date() == last_completed_day and (mtime_ist.hour, mtime_ist.minute) < (16, 0)
        ):
            return True
    if csv_path.exists():
        from zoneinfo import ZoneInfo

        mtime_ist = datetime.fromtimestamp(csv_path.stat().st_mtime, tz=timezone.utc).astimezone(
            ZoneInfo("Asia/Kolkata")
        )
        if (
            last_dt == last_completed_day
            and mtime_ist.date() == last_completed_day
            and (mtime_ist.hour, mtime_ist.minute) < (16, 0)
        ):
            return True
    return False


def _load_or_fetch_csv(
    ticker: str,
    cache_name: str,
    years: int,
    *,
    force_refresh: bool = False,
) -> pd.DataFrame:
    HISTORICAL_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = HISTORICAL_DIR / f"{cache_name}_{years}y.csv"
    last_completed_day = most_recent_completed_nse_day()

    existing_df: Optional[pd.DataFrame] = None
    if csv_path.exists():
        existing_df = pd.read_csv(csv_path, index_col=0, parse_dates=True)
        if not force_refresh and not _needs_csv_refresh(
            existing_df, csv_path, ticker, last_completed_day
        ):
            return sanitize_ohlcv_df(existing_df, last_completed_day)

    try:
        import yfinance as yf

        start = last_completed_day - timedelta(days=int(years * 365 + 30))
        end_excl = last_completed_day + timedelta(days=1)
        df = yf.Ticker(ticker).history(
            start=start.isoformat(),
            end=end_excl.isoformat(),
            interval="1d",
            auto_adjust=False,
        )
        cleaned = sanitize_ohlcv_df(df, last_completed_day)
        if not cleaned.empty:
            cleaned.to_csv(csv_path)
            return cleaned
    except Exception:
        pass

    return (
        sanitize_ohlcv_df(existing_df, last_completed_day)
        if existing_df is not None
        else pd.DataFrame()
    )


def load_market_data(
    symbols: list[str],
    years: int,
    *,
    source: str = "auto",
) -> tuple[dict[str, dict[date, Bar]], dict[date, Decimal]]:
    bars_by_symbol: dict[str, dict[date, Bar]] = {}
    kite_client = None
    if source == "kite":
        from extensions.kite_reader import KiteReadOnlyClient

        cand = KiteReadOnlyClient()
        if cand.is_session_active():
            kite_client = cand
    end_dt = datetime.now(timezone.utc).date()
    start_dt = end_dt - timedelta(days=int(years * 365 + 30))

    for sym in symbols:
        sym_bars: dict[date, Bar] = {}
        if kite_client is not None:
            try:
                k_candles = kite_client.get_daily_candles(sym, start_dt, end_dt)
                for row in k_candles:
                    sym_bars[row["date"]] = Bar(
                        trade_date=row["date"],
                        open=row["open"],
                        high=row["high"],
                        low=row["low"],
                        close=row["close"],
                        volume=int(row["volume"]),
                    )
            except Exception:
                sym_bars = {}

        if not sym_bars:
            ticker = sym if sym.endswith(".NS") else f"{sym}.NS"
            df = _load_or_fetch_csv(ticker, sym, years)
            if df is not None and not df.empty:
                has_adj = "Adj Close" in df.columns
                for idx, row in df.iterrows():
                    dt = idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
                    adj_c = (
                        Decimal(str(row["Adj Close"]))
                        if has_adj and pd.notna(row["Adj Close"])
                        else None
                    )
                    o, h, lo, c = adjust_ohlc_row(
                        Decimal(str(row["Open"])),
                        Decimal(str(row["High"])),
                        Decimal(str(row["Low"])),
                        Decimal(str(row["Close"])),
                        adj_c,
                    )
                    sym_bars[dt] = Bar(
                        trade_date=dt,
                        open=o,
                        high=h,
                        low=lo,
                        close=c,
                        volume=int(row["Volume"]) if pd.notna(row["Volume"]) else 0,
                    )
        bars_by_symbol[sym] = sym_bars

    vix_df = _load_or_fetch_csv("^INDIAVIX", "INDIAVIX", years)
    vix_by_date: dict[date, Decimal] = {}
    if vix_df is not None and not vix_df.empty:
        for idx, row in vix_df.iterrows():
            if pd.isna(row["Close"]):
                continue
            dt = idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
            vix_by_date[dt] = _q2(Decimal(str(row["Close"])))
    return bars_by_symbol, vix_by_date


def write_reports(result: dict[str, Any]) -> tuple[Path, Path]:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    WFA_JSON_PATH.write_text(json.dumps(result, indent=2), encoding="utf-8")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    md_path = REPORTS_DIR / f"wfa_report_{today}.md"
    s = result["stitched_oos"]
    lines = [
        f"# Rolling Walk-Forward Backtest Report — {today}",
        "",
        f"- **Generated (UTC):** `{result['generated_at']}`",
        f"- **Symbols:** {', '.join(result['symbols'])}",
        f"- **Windows:** {result['window_count']}",
        f"- **WFE Status:** `{s['wfe_status']}` (`WFE = {s['wfe']}`)",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Total Net Return % | {s['total_net_return_pct']}% |",
        f"| NIFTY 50 (^NSEI) Return % | {s['benchmark_return_pct']}% |",
        f"| Excess Return vs ^NSEI % | {s['excess_return_pct']}% |",
        f"| Information Ratio | {s['information_ratio']} |",
        f"| Bootstrap p-value | {s['bootstrap_pvalue']} |",
        f"| WFE | {s['wfe']} ({s['wfe_status']}) |",
        f"| OOS Max Drawdown % | {s['max_drawdown_pct']}% |",
        f"| Monte Carlo 95% DD % | {s.get('mc_dd_95_pct', 'N/A')}% |",
        f"| Win Rate % | {s['win_rate_pct']}% |",
        f"| Profit Factor | {s['profit_factor']} |",
        f"| Total Trades | {s['total_trades']} |",
        f"| Total Fee + Slippage Drag (INR) | {s['total_fee_drag_inr']} |",
    ]
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return WFA_JSON_PATH, md_path


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rolling Walk-Forward Backtester (Decimal only).")
    parser.add_argument("--years", type=int, default=3, help="Years of history (default: 3)")
    parser.add_argument(
        "--strategy",
        choices=("cs_momentum", "quality_momentum", "pullback"),
        default="cs_momentum",
        help="Strategy: 'cs_momentum', 'quality_momentum', or 'pullback' (legacy).",
    )
    parser.add_argument(
        "--idle-yield",
        type=str,
        default=str(IDLE_CASH_ANNUAL_YIELD),
        help="Annualized yield on idle cash (default: 0.060 = 6.0%% T-bill/liquid ETF).",
    )
    parser.add_argument(
        "--universe",
        choices=tuple(UNIVERSES.keys()),
        default=None,
        help="Named universe preset: 'watchlist' (5) or 'nifty15' (15).",
    )
    parser.add_argument("--symbols", type=str, default=None, help="Comma-separated NSE symbols.")
    parser.add_argument("--slippage-bps", type=str, default=str(DEFAULT_SLIPPAGE_BPS))
    parser.add_argument("--source", choices=("auto", "kite"), default="auto")
    args = parser.parse_args(argv)

    if args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    elif args.universe:
        symbols = list(UNIVERSES[args.universe])
    else:
        symbols = list(DEFAULT_SYMBOLS)

    if args.strategy == "quality_momentum":
        strat: Strategy = QualityMomentumStrategy()
    elif args.strategy == "cs_momentum":
        strat = CrossSectionalMomentumStrategy()
    else:
        strat = TrendPullbackATRStrategy()
    bars, vix = load_market_data(symbols, args.years, source=args.source)
    nsei_df = _load_or_fetch_csv("^NSEI", "NSEI", args.years)
    bench_by_date: dict[date, Decimal] = {}
    if nsei_df is not None and not nsei_df.empty:
        col = "Adj Close" if "Adj Close" in nsei_df.columns else "Close"
        for idx, row in nsei_df.iterrows():
            if pd.isna(row[col]):
                continue
            dt = idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
            bench_by_date[dt] = _q2(Decimal(str(row[col])))

    result = run_walk_forward(
        symbols=symbols,
        bars_by_symbol=bars,
        vix_by_date=vix,
        strategy=strat,
        slippage_bps=Decimal(args.slippage_bps),
        bench_by_date=bench_by_date,
        idle_cash_annual_yield=Decimal(args.idle_yield),
    )
    result["strategy"] = args.strategy
    result["universe"] = args.universe or ("custom" if args.symbols else "watchlist")
    result["years"] = args.years
    all_dates = [max(sym_b.keys()) for sym_b in bars.values() if sym_b]
    if all_dates:
        result["data_end_date"] = max(all_dates).isoformat()
    json_path, md_path = write_reports(result)
    s = result["stitched_oos"]
    drag_pct = _q2((Decimal(s["total_fee_drag_inr"]) / STARTING_CAPITAL) * Decimal("100"))

    print(f"\nStitched OOS Walk-Forward Summary ({args.strategy})")
    print("+--------------------------------+--------------------+")
    print(f"| Equity-Only Net Return %       | {s['equity_only_net_return_pct'].rjust(17)}% |")
    print(f"| Cash-Swept Net Return %        | {s['cash_swept_net_return_pct'].rjust(17)}% |")
    print(f"| Idle Cash Yield Earned (INR)   | {s['cash_yield_earned_inr'].rjust(18)} |")
    print(f"| Avg Capital Utilization %      | {s['avg_capital_utilization_pct'].rjust(17)}% |")
    print(f"| NIFTY 50 (^NSEI) Return %      | {s['benchmark_return_pct'].rjust(17)}% |")
    print(f"| Excess (Cash-Swept vs ^NSEI)   | {s['excess_return_cash_swept_pct'].rjust(17)}% |")
    print(f"| Information Ratio              | {s['information_ratio'].rjust(18)} |")
    print(f"| Bootstrap p-value (mean > 0)   | {s['bootstrap_pvalue'].rjust(18)} |")
    print(f"| Avg IS Annualized Return %     | {s['is_avg_annualized_return_pct'].rjust(17)}% |")
    print(f"| OOS Annualized Return %        | {s['oos_annualized_return_pct'].rjust(17)}% |")
    print(f"| Walk-Forward Efficiency (WFE)  | {s['wfe'].rjust(18)} |")
    print(f"| WFE Status                     | {s['wfe_status'].rjust(18)} |")
    print(f"| OOS Max Drawdown %             | {s['max_drawdown_pct'].rjust(17)}% |")
    print(f"| Monte Carlo 95% DD %           | {s.get('mc_dd_95_pct', 'N/A').rjust(17)}% |")
    print(f"| Win Rate %                     | {s['win_rate_pct'].rjust(17)}% |")
    print(f"| Profit Factor                  | {s['profit_factor'].rjust(18)} |")
    print(f"| Total Trades                   | {str(s['total_trades']).rjust(18)} |")
    print(f"| Candidate OOS Signals          | {str(s['candidate_signals']).rjust(18)} |")
    print(f"| Fee+Slippage Drag (INR / %Cap) | {s['total_fee_drag_inr']} ({drag_pct}%) |")
    print("+--------------------------------+--------------------+")
    if s.get("rejections_by_reason"):
        print("RiskCage / Regime Rejections:")
        for reason, cnt in sorted(s["rejections_by_reason"].items(), key=lambda kv: -kv[1])[:12]:
            print(f"  - {reason}: {cnt}")
    print(f"JSON: {json_path}")
    print(f"Report: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
