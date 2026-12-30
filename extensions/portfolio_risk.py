"""Deterministic Decimal 60-day pairwise correlation & portfolio beta math.

Shared by RiskCage, backtest_wfa.py, and read-only dashboard.py so backtests
and live paper execution enforce identical risk physics.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

MAX_PAIRWISE_CORR = Decimal("0.75")
MAX_PORTFOLIO_BETA_CALM = Decimal("1.35")
MAX_PORTFOLIO_BETA_ELEVATED = Decimal("1.00")
MIN_OVERLAPPING_RETURNS = 30
CORR_WINDOW_RETURNS = 60

FOUR_DP = Decimal("0.0001")
TWO_DP = Decimal("0.01")
ZERO = Decimal("0")

DEFAULT_HIST_DIR = Path(__file__).resolve().parent.parent / "data" / "historical"


def _q4(val: Decimal) -> Decimal:
    return val.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def compute_returns_from_closes(closes: list[tuple[date, Decimal]]) -> dict[date, Decimal]:
    """Convert ordered (date, close) pairs into simple daily returns in Decimal."""
    ordered = sorted(closes, key=lambda kv: kv[0])
    rets: dict[date, Decimal] = {}
    for i in range(1, len(ordered)):
        prev_c = ordered[i - 1][1]
        cur_dt, cur_c = ordered[i]
        if prev_c > ZERO and cur_c > ZERO:
            rets[cur_dt] = (cur_c - prev_c) / prev_c
    return rets


def load_daily_returns_from_csv(
    symbol: str,
    *,
    hist_dir: Optional[Path] = None,
    max_bars: int = 120,
) -> dict[date, Decimal]:
    """Load strictly local CSV daily returns without any network calls."""
    hdir = hist_dir or DEFAULT_HIST_DIR
    if not hdir.exists():
        return {}
    cache_name = "NSEI" if symbol.upper() in ("^NSEI", "NSEI") else symbol.upper()
    candidates = sorted(hdir.glob(f"{cache_name}_*.csv"))
    if not candidates:
        return {}
    try:
        import pandas as pd

        df = pd.read_csv(candidates[-1], index_col=0, parse_dates=True)
        if df is None or len(df) < 2:
            return {}
        col = "Adj Close" if "Adj Close" in df.columns else "Close"
        tail = df[[col]].dropna().tail(max_bars)
        closes: list[tuple[date, Decimal]] = []
        for idx, row in tail.iterrows():
            dt = idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
            try:
                c = Decimal(str(row[col]))
            except (InvalidOperation, ValueError):
                continue
            if c.is_finite() and c > ZERO:
                closes.append((dt, c))
        return compute_returns_from_closes(closes)
    except Exception:
        return {}


def compute_pairwise_correlation(
    ret_a: dict[date, Decimal],
    ret_b: dict[date, Decimal],
    *,
    window: int = CORR_WINDOW_RETURNS,
    min_obs: int = MIN_OVERLAPPING_RETURNS,
) -> Optional[Decimal]:
    """Compute trailing Pearson correlation in Decimal across aligned dates."""
    common = sorted(set(ret_a.keys()) & set(ret_b.keys()))[-window:]
    if len(common) < min_obs:
        return None
    n = Decimal(len(common))
    xs = [ret_a[d] for d in common]
    ys = [ret_b[d] for d in common]
    mx = sum(xs, ZERO) / n
    my = sum(ys, ZERO) / n
    cov = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO)
    vx = sum(((x - mx) ** 2 for x in xs), ZERO)
    vy = sum(((y - my) ** 2 for y in ys), ZERO)
    if vx <= ZERO or vy <= ZERO:
        return None
    corr = cov / (vx.sqrt() * vy.sqrt())
    return _q4(max(Decimal("-1"), min(Decimal("1"), corr)))


def compute_beta(
    ret_stock: dict[date, Decimal],
    ret_bench: dict[date, Decimal],
    *,
    window: int = CORR_WINDOW_RETURNS,
    min_obs: int = MIN_OVERLAPPING_RETURNS,
) -> Optional[Decimal]:
    """Compute trailing beta Cov(stock, bench) / Var(bench) in Decimal."""
    common = sorted(set(ret_stock.keys()) & set(ret_bench.keys()))[-window:]
    if len(common) < min_obs:
        return None
    n = Decimal(len(common))
    xs = [ret_stock[d] for d in common]
    bs = [ret_bench[d] for d in common]
    mx = sum(xs, ZERO) / n
    mb = sum(bs, ZERO) / n
    cov = sum(((x - mx) * (b - mb) for x, b in zip(xs, bs)), ZERO)
    vb = sum(((b - mb) ** 2 for b in bs), ZERO)
    if vb <= ZERO:
        return None
    return _q4(cov / vb)


def evaluate_portfolio_corr_and_beta(
    *,
    candidate_symbol: str,
    candidate_notional: Decimal,
    open_positions: list[tuple[str, int, Decimal, str]],
    equity: Decimal,
    vix_regime: str,
    returns_by_symbol: dict[str, dict[date, Decimal]],
    bench_returns: dict[date, Decimal],
    max_corr: Decimal = MAX_PAIRWISE_CORR,
) -> tuple[Optional[str], str, dict[str, Any]]:
    """Return (reject_code, reason, metrics_dict). reject_code is None if approved/skipped."""
    cand_sym = candidate_symbol.upper()
    cand_ret = returns_by_symbol.get(cand_sym) or {}
    notes: list[str] = []
    max_observed_corr: Optional[Decimal] = None
    most_corr_sym: Optional[str] = None

    # 1. Pairwise correlation against every OPEN position
    for o_sym_raw, _o_qty, _o_entry, _o_sec in open_positions:
        o_sym = o_sym_raw.upper()
        o_ret = returns_by_symbol.get(o_sym) or {}
        corr = compute_pairwise_correlation(cand_ret, o_ret)
        if corr is None:
            notes.append(f"corr({cand_sym},{o_sym}): skipped (<{MIN_OVERLAPPING_RETURNS} bars)")
            continue
        if max_observed_corr is None or corr > max_observed_corr:
            max_observed_corr = corr
            most_corr_sym = o_sym
        if corr > max_corr:
            return (
                "CORRELATION_CAP",
                f"CORRELATION_CAP: corr({cand_sym}, {o_sym}) = {corr} > {max_corr}",
                {
                    "correlated_symbol": o_sym,
                    "correlation": str(corr),
                    "max_pairwise_corr": str(max_corr),
                },
            )

    # 2. Equity-weighted portfolio beta (open positions + candidate) vs ^NSEI
    beta_cap = MAX_PORTFOLIO_BETA_CALM if vix_regime == "CALM" else MAX_PORTFOLIO_BETA_ELEVATED
    weighted_beta = ZERO
    total_beta_tested = 0
    if equity > ZERO and bench_returns:
        cand_beta = compute_beta(cand_ret, bench_returns)
        if cand_beta is not None:
            weighted_beta += (candidate_notional / equity) * cand_beta
            total_beta_tested += 1
        else:
            notes.append(f"beta({cand_sym}): skipped (<{MIN_OVERLAPPING_RETURNS} bars)")
        for o_sym_raw, o_qty, o_entry, _o_sec in open_positions:
            o_sym = o_sym_raw.upper()
            o_notional = o_entry * Decimal(o_qty)
            o_beta = compute_beta(returns_by_symbol.get(o_sym) or {}, bench_returns)
            if o_beta is not None:
                weighted_beta += (o_notional / equity) * o_beta
                total_beta_tested += 1
            else:
                notes.append(f"beta({o_sym}): skipped (<{MIN_OVERLAPPING_RETURNS} bars)")
    else:
        notes.append("beta: skipped (missing ^NSEI returns or zero equity)")

    proj_beta = _q2(weighted_beta) if total_beta_tested > 0 else None
    if proj_beta is not None and proj_beta > beta_cap:
        return (
            "PORTFOLIO_BETA_CAP",
            f"PORTFOLIO_BETA_CAP: projected beta {proj_beta} > {beta_cap} ({vix_regime})",
            {
                "projected_portfolio_beta": str(proj_beta),
                "max_portfolio_beta": str(beta_cap),
                "vix_regime": vix_regime,
            },
        )

    return (
        None,
        "OK",
        {
            "max_pairwise_corr": str(max_observed_corr) if max_observed_corr is not None else None,
            "most_correlated_symbol": most_corr_sym,
            "projected_portfolio_beta": str(proj_beta) if proj_beta is not None else None,
            "max_portfolio_beta": str(beta_cap),
            "corr_beta_note": "; ".join(notes) if notes else "checked",
        },
    )
