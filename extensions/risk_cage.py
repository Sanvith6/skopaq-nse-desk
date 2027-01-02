"""Deterministic, non-LLM Risk Cage and 2026 NSE fee estimator (Decimal only)."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from extensions.portfolio_risk import (
    evaluate_portfolio_corr_and_beta,
    load_daily_returns_from_csv,
)
from extensions.regime_guard import VixRegime, classify_vix_regime, get_current_regime

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
SECTOR_MAP_PATH = Path(__file__).resolve().parent / "sector_map.json"
IST = ZoneInfo("Asia/Kolkata")
TWO_DP = Decimal("0.01")
ONE_RUPEE = Decimal("1")

# Hard-coded invariants (cannot be overridden by any LLM output)
MAX_RISK_PER_TRADE_PCT = Decimal("0.01")  # 1.0% of current equity (scaled by VIX regime)
MAX_ALLOCATION_PCT = Decimal("0.20")  # 20.0% of current equity
MAX_OPEN_POSITIONS = 5  # reduced to 3 in STRESS regime
MAX_OPEN_PER_SECTOR = 2
MAX_SECTOR_EXPOSURE_PCT = Decimal("0.35")  # 35.0% of current equity
MIN_REWARD_TO_RISK = Decimal("1.50")  # raised in ELEVATED (1.75) & STRESS (2.00)
DAILY_DRAWDOWN_KILL_PCT = Decimal("0.02")  # 2.0% drawdown from daily peak

# 2026 NSE statutory charge constants (Decimal fractions)
DEFAULT_SLIPPAGE_BPS = Decimal("10")  # 10 bps
STT_DELIVERY_RATE = Decimal("0.001")  # 0.1% on both buy and sell
STT_INTRADAY_SELL_RATE = Decimal("0.00025")  # 0.025% sell-side only
STT_FUTURES_SELL_RATE = Decimal("0.0005")  # 0.05% sell-side only
STT_OPTIONS_SELL_RATE = Decimal("0.0015")  # 0.15% sell-side/exercised
EXCHANGE_TXN_RATE = Decimal("0.0000297")  # 0.00297%
SEBI_TURNOVER_RATE = Decimal("0.000001")  # Rs 10 per crore
STAMP_DUTY_BUY_RATE = Decimal("0.00015")  # 0.015% buy-side only (delivery)
GST_RATE = Decimal("0.18")  # 18% on brokerage + exchange + SEBI fees


@dataclass(frozen=True)
class FeeBreakdown:
    turnover: Decimal
    side: str
    segment: str
    slippage: Decimal
    brokerage: Decimal
    stt: Decimal
    exchange_fee: Decimal
    sebi_fee: Decimal
    stamp_duty: Decimal
    gst: Decimal
    total_fees: Decimal
    total_charges: Decimal


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    symbol: str
    side: str
    sector: str
    qty: int
    reason: str
    reward_to_risk: Optional[Decimal]
    estimated_charges: Optional[FeeBreakdown]
    vix_regime: str
    vix_value: Optional[Decimal]
    details: dict[str, Any]


def evaluate_entry_gap(
    proposed_entry: Decimal,
    stop_loss: Decimal,
    target_price: Decimal,
    current_market_price: Decimal,
    *,
    max_gap_chase_pct: Decimal = Decimal("1.50"),
    min_rr: Decimal = MIN_REWARD_TO_RISK,
    side: str = "LONG",
) -> tuple[bool, str, dict[str, Any]]:
    """Deterministic pre-open gap-chase & stop-breach guard (strictly Decimal)."""
    entry = _q2(proposed_entry)
    stop = _q2(stop_loss)
    target = _q2(target_price)
    cmp_val = _q2(current_market_price)
    norm_side = side.strip().upper()
    if entry <= Decimal("0") or cmp_val <= Decimal("0"):
        return False, "GAP_INVALID_PRICE", {"proposed_entry": str(entry), "cmp": str(cmp_val)}

    is_short = norm_side in ("SHORT", "SELL")
    if not is_short:
        gap_pct = _q2(((cmp_val - entry) / entry) * Decimal("100"))
        if cmp_val <= stop:
            return (
                False,
                "GAP_STOP_BREACHED",
                {
                    "proposed_entry": str(entry),
                    "current_market_price": str(cmp_val),
                    "stop_loss": str(stop),
                    "gap_pct": str(gap_pct),
                    "live_rr": "0.00",
                },
            )
        risk = cmp_val - stop
        reward = target - cmp_val
        live_rr = _q2(reward / risk) if risk > Decimal("0") else Decimal("0.00")
        if gap_pct > max_gap_chase_pct:
            return (
                False,
                "GAP_CHASE_BLOCKED",
                {
                    "proposed_entry": str(entry),
                    "current_market_price": str(cmp_val),
                    "gap_pct": str(gap_pct),
                    "max_gap_chase_pct": str(max_gap_chase_pct),
                    "live_rr": str(live_rr),
                },
            )
        if live_rr < min_rr:
            return (
                False,
                "GAP_CHASE_BLOCKED",
                {
                    "proposed_entry": str(entry),
                    "current_market_price": str(cmp_val),
                    "gap_pct": str(gap_pct),
                    "live_rr": str(live_rr),
                    "min_rr": str(min_rr),
                },
            )
    else:
        gap_pct = _q2(((entry - cmp_val) / entry) * Decimal("100"))
        if cmp_val >= stop:
            return (
                False,
                "GAP_STOP_BREACHED",
                {
                    "proposed_entry": str(entry),
                    "current_market_price": str(cmp_val),
                    "stop_loss": str(stop),
                    "gap_pct": str(gap_pct),
                    "live_rr": "0.00",
                },
            )
        risk = stop - cmp_val
        reward = cmp_val - target
        live_rr = _q2(reward / risk) if risk > Decimal("0") else Decimal("0.00")
        if gap_pct > max_gap_chase_pct or live_rr < min_rr:
            return (
                False,
                "GAP_CHASE_BLOCKED",
                {
                    "proposed_entry": str(entry),
                    "current_market_price": str(cmp_val),
                    "gap_pct": str(gap_pct),
                    "live_rr": str(live_rr),
                    "min_rr": str(min_rr),
                },
            )

    return (
        True,
        "GAP_OK",
        {
            "proposed_entry": str(entry),
            "current_market_price": str(cmp_val),
            "gap_pct": str(gap_pct),
            "live_rr": str(live_rr),
            "min_rr": str(min_rr),
        },
    )


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _round_rupee(value: Decimal) -> Decimal:
    return value.quantize(ONE_RUPEE, rounding=ROUND_HALF_UP).quantize(TWO_DP)


def load_sector_map(path: Path = SECTOR_MAP_PATH) -> dict[str, str]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {str(k).upper(): str(v).upper() for k, v in raw.items()}


def get_symbol_sector(symbol: str, sector_map: Optional[dict[str, str]] = None) -> str:
    mapping = sector_map if sector_map is not None else load_sector_map()
    return mapping.get(symbol.strip().upper(), "UNKNOWN")


def estimate_nse_charges(
    turnover: Decimal,
    side: str,
    segment: str = "DELIVERY",
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
    brokerage: Decimal = Decimal("0.00"),
) -> FeeBreakdown:
    """Estimate 2026 NSE statutory charges and slippage strictly in Decimal."""
    if turnover < Decimal("0"):
        raise ValueError(f"turnover must be non-negative, got {turnover}")
    if slippage_bps < Decimal("0"):
        raise ValueError(f"slippage_bps must be non-negative, got {slippage_bps}")

    norm_side = side.strip().upper()
    if norm_side not in ("BUY", "SELL", "LONG", "SHORT"):
        raise ValueError(f"Unsupported side: {side!r}")

    norm_seg = segment.strip().upper()
    if norm_seg not in ("DELIVERY", "INTRADAY", "FUTURES", "OPTIONS"):
        raise ValueError(f"Unsupported segment: {segment!r}")

    is_buy = norm_side in ("BUY", "LONG")
    is_sell = not is_buy

    if norm_seg == "DELIVERY":
        stt = _round_rupee(turnover * STT_DELIVERY_RATE)
        stamp_duty = _q2(turnover * STAMP_DUTY_BUY_RATE) if is_buy else Decimal("0.00")
    elif norm_seg == "INTRADAY":
        stt = _round_rupee(turnover * STT_INTRADAY_SELL_RATE) if is_sell else Decimal("0.00")
        stamp_duty = _q2(turnover * Decimal("0.00003")) if is_buy else Decimal("0.00")
    elif norm_seg == "FUTURES":
        stt = _round_rupee(turnover * STT_FUTURES_SELL_RATE) if is_sell else Decimal("0.00")
        stamp_duty = _q2(turnover * Decimal("0.00002")) if is_buy else Decimal("0.00")
    else:  # OPTIONS
        stt = _round_rupee(turnover * STT_OPTIONS_SELL_RATE) if is_sell else Decimal("0.00")
        stamp_duty = _q2(turnover * Decimal("0.00003")) if is_buy else Decimal("0.00")

    slippage = _q2(turnover * (slippage_bps / Decimal("10000")))
    brokerage_d = _q2(brokerage)
    exchange_fee = _q2(turnover * EXCHANGE_TXN_RATE)
    sebi_fee = _q2(turnover * SEBI_TURNOVER_RATE)
    gst = _q2((brokerage_d + exchange_fee + sebi_fee) * GST_RATE)

    total_fees = _q2(brokerage_d + stt + exchange_fee + sebi_fee + stamp_duty + gst)
    total_charges = _q2(total_fees + slippage)

    return FeeBreakdown(
        turnover=_q2(turnover),
        side=norm_side,
        segment=norm_seg,
        slippage=slippage,
        brokerage=brokerage_d,
        stt=stt,
        exchange_fee=exchange_fee,
        sebi_fee=sebi_fee,
        stamp_duty=stamp_duty,
        gst=gst,
        total_fees=total_fees,
        total_charges=total_charges,
    )


class RiskCage:
    """Hard-coded, PostgreSQL-backed deterministic risk gate."""

    def __init__(
        self,
        db_dsn: Optional[str] = None,
        sector_map: Optional[dict[str, str]] = None,
        regime_override: Optional[VixRegime] = None,
    ) -> None:
        self._db_dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
        self._sector_map = sector_map if sector_map is not None else load_sector_map()
        self._regime_override = regime_override

    def _active_regime(self) -> VixRegime:
        if self._regime_override is not None:
            return self._regime_override
        try:
            return get_current_regime()
        except Exception:
            return classify_vix_regime(None, source="fail_safe")

    def _log_event(
        self,
        conn: psycopg.Connection[Any],
        *,
        symbol: str,
        action: str,
        decision: str,
        reason: str,
        details: dict[str, Any],
    ) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO risk_events (symbol, action, decision, reason, details)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (symbol, action, decision, reason, Jsonb(details)),
            )

    def _get_state_and_open(
        self,
        conn: psycopg.Connection[Any],
    ) -> tuple[dict[str, Any], list[tuple[str, int, Decimal, str]]]:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT starting_capital, cash_balance, daily_peak_equity,
                       kill_switch_active, kill_switch_reason, kill_switch_at
                FROM paper_portfolio_state
                WHERE id = 1
                FOR UPDATE
                """
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("paper_portfolio_state row id=1 missing; apply schema.sql")

            state = {
                "starting_capital": row[0],
                "cash_balance": row[1],
                "daily_peak_equity": row[2],
                "kill_switch_active": bool(row[3]),
                "kill_switch_reason": row[4],
                "kill_switch_at": row[5],
            }

            cur.execute(
                """
                SELECT symbol, qty, entry_price, sector
                FROM paper_positions
                WHERE status = 'OPEN'
                """
            )
            open_positions = [
                (r[0], int(r[1]), r[2], (r[3] or get_symbol_sector(r[0], self._sector_map)).upper())
                for r in cur.fetchall()
            ]
        return state, open_positions

    def _reject(
        self,
        conn: psycopg.Connection[Any],
        *,
        symbol: str,
        side: str,
        sector: str,
        regime: VixRegime,
        reason: str,
        reward_to_risk: Optional[Decimal] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> RiskDecision:
        payload = {
            "sector": sector,
            "vix_regime": regime.regime,
            "vix_value": str(regime.vix_value) if regime.vix_value is not None else None,
            "risk_multiplier": str(regime.risk_multiplier),
            "min_rr": str(regime.min_rr),
            **(details or {}),
        }
        self._log_event(
            conn,
            symbol=symbol,
            action=side,
            decision="REJECTED",
            reason=reason,
            details=payload,
        )
        conn.commit()
        return RiskDecision(
            approved=False,
            symbol=symbol,
            side=side,
            sector=sector,
            qty=0,
            reason=reason,
            reward_to_risk=reward_to_risk,
            estimated_charges=None,
            vix_regime=regime.regime,
            vix_value=regime.vix_value,
            details=payload,
        )

    def reset_kill_switch(self, reset_peak_to_current: bool = True) -> None:
        """Explicitly clear the persisted kill switch via operator action."""
        with psycopg.connect(self._db_dsn) as conn:
            state, open_positions = self._get_state_and_open(conn)
            open_value = sum(
                (entry * Decimal(qty) for _, qty, entry, _ in open_positions),
                Decimal("0.00"),
            )
            current_equity = _q2(state["cash_balance"] + open_value)
            with conn.cursor() as cur:
                if reset_peak_to_current:
                    cur.execute(
                        """
                        UPDATE paper_portfolio_state
                        SET kill_switch_active = FALSE,
                            kill_switch_reason = NULL,
                            kill_switch_at = NULL,
                            daily_peak_equity = %s
                        WHERE id = 1
                        """,
                        (current_equity,),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE paper_portfolio_state
                        SET kill_switch_active = FALSE,
                            kill_switch_reason = NULL,
                            kill_switch_at = NULL
                        WHERE id = 1
                        """
                    )
            self._log_event(
                conn,
                symbol="SYSTEM",
                action="RESET_KILL_SWITCH",
                decision="APPROVED",
                reason="Kill switch explicitly reset by operator CLI",
                details={
                    "reset_peak_to_current": reset_peak_to_current,
                    "current_equity": str(current_equity),
                },
            )
            conn.commit()

    def evaluate_against_state(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: Decimal,
        stop_loss: Decimal,
        target_price: Decimal,
        state: dict[str, Any],
        open_positions: list[tuple[str, int, Decimal, str]],
        regime: Optional[VixRegime] = None,
        current_equity: Optional[Decimal] = None,
        slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
        segment: str = "DELIVERY",
        returns_by_symbol: Optional[dict[str, dict[Any, Decimal]]] = None,
        bench_returns: Optional[dict[Any, Decimal]] = None,
    ) -> tuple[RiskDecision, bool, Optional[str], Optional[Decimal]]:
        """Evaluate invariants against an explicit state snapshot (no DB I/O).

        Returns (decision, latch_kill_switch, latch_reason, updated_peak_equity).
        Reused verbatim by both live RiskCage.evaluate() and backtest_wfa.py.
        """
        sym = symbol.strip().upper()
        norm_side = side.strip().upper()
        if norm_side == "BUY":
            norm_side = "LONG"
        elif norm_side == "SELL":
            norm_side = "SHORT"

        if not sym or norm_side not in ("LONG", "SHORT"):
            raise ValueError(f"Invalid symbol={symbol!r} or side={side!r}")
        if entry_price <= Decimal("0") or stop_loss <= Decimal("0") or target_price <= Decimal("0"):
            raise ValueError("entry_price, stop_loss, and target_price must be positive Decimals")

        sector = get_symbol_sector(sym, self._sector_map)
        active_regime = regime if regime is not None else self._active_regime()
        max_open_limit = min(MAX_OPEN_POSITIONS, active_regime.max_open_positions)
        min_rr_limit = active_regime.min_rr

        open_value = sum(
            (entry * Decimal(qty) for _, qty, entry, _ in open_positions),
            Decimal("0.00"),
        )
        equity = (
            _q2(current_equity)
            if current_equity is not None
            else _q2(state["cash_balance"] + open_value)
        )
        peak_equity = state["daily_peak_equity"]
        updated_peak: Optional[Decimal] = None

        def _make_reject(
            reason: str,
            reward_to_risk: Optional[Decimal] = None,
            extra: Optional[dict[str, Any]] = None,
        ) -> RiskDecision:
            payload = {
                "sector": sector,
                "vix_regime": active_regime.regime,
                "vix_value": (
                    str(active_regime.vix_value) if active_regime.vix_value is not None else None
                ),
                "risk_multiplier": str(active_regime.risk_multiplier),
                "min_rr": str(active_regime.min_rr),
                **(extra or {}),
            }
            return RiskDecision(
                approved=False,
                symbol=sym,
                side=norm_side,
                sector=sector,
                qty=0,
                reason=reason,
                reward_to_risk=reward_to_risk,
                estimated_charges=None,
                vix_regime=active_regime.regime,
                vix_value=active_regime.vix_value,
                details=payload,
            )

        # 1. Existing kill-switch check
        if state["kill_switch_active"]:
            return (
                _make_reject(
                    f"Kill switch active: {state['kill_switch_reason']} "
                    f"(at {state['kill_switch_at']})",
                    extra={"equity": str(equity), "daily_peak_equity": str(peak_equity)},
                ),
                False,
                None,
                None,
            )

        # 2. Daily drawdown kill-switch check
        if peak_equity > Decimal("0"):
            drawdown_pct = (peak_equity - equity) / peak_equity
            if drawdown_pct >= DAILY_DRAWDOWN_KILL_PCT:
                now_ist = datetime.now(IST)
                reason = (
                    f"Daily drawdown {(drawdown_pct * Decimal('100')):.2f}% "
                    f"breached limit {(DAILY_DRAWDOWN_KILL_PCT * Decimal('100')):.2f}% "
                    f"(equity={equity}, peak={peak_equity})"
                )
                return (
                    _make_reject(
                        reason,
                        extra={
                            "equity": str(equity),
                            "daily_peak_equity": str(peak_equity),
                            "drawdown_pct": str(_q2(drawdown_pct * Decimal("100"))),
                            "kill_switch_at_ist": now_ist.isoformat(),
                        },
                    ),
                    True,
                    reason,
                    None,
                )
            if equity > peak_equity:
                peak_equity = equity
                updated_peak = equity

        # 3. Duplicate open symbol check
        open_symbols = {p[0].upper() for p in open_positions}
        if sym in open_symbols:
            return (
                _make_reject(
                    f"Duplicate OPEN position rejected for symbol {sym}",
                    extra={"open_symbols": sorted(open_symbols)},
                ),
                False,
                None,
                updated_peak,
            )

        # 4. Max concurrent open positions check (scaled by VIX STRESS regime)
        if len(open_positions) >= max_open_limit:
            return (
                _make_reject(
                    f"Max concurrent OPEN positions reached "
                    f"({max_open_limit} in {active_regime.regime} regime)",
                    extra={"open_count": len(open_positions), "max_open_limit": max_open_limit},
                ),
                False,
                None,
                updated_peak,
            )

        # 5. Sector concurrent position count cap (max 2 per sector)
        sector_positions = [p for p in open_positions if p[3] == sector]
        if len(sector_positions) >= MAX_OPEN_PER_SECTOR:
            return (
                _make_reject(
                    f"Sector count cap reached for {sector}: "
                    f"{len(sector_positions)} open (max {MAX_OPEN_PER_SECTOR})",
                    extra={
                        "sector_open_count": len(sector_positions),
                        "max_open_per_sector": MAX_OPEN_PER_SECTOR,
                    },
                ),
                False,
                None,
                updated_peak,
            )

        # 6. Stop-loss / Target directional validity & VIX-scaled Reward-to-Risk check
        if norm_side == "LONG":
            risk_per_share = entry_price - stop_loss
            reward_per_share = target_price - entry_price
        else:
            risk_per_share = stop_loss - entry_price
            reward_per_share = entry_price - target_price

        if risk_per_share <= Decimal("0"):
            return (
                _make_reject(
                    f"Invalid stop_loss {stop_loss} for {norm_side} entry {entry_price}",
                    extra={
                        "entry_price": str(entry_price),
                        "stop_loss": str(stop_loss),
                        "target_price": str(target_price),
                    },
                ),
                False,
                None,
                updated_peak,
            )
        if reward_per_share <= Decimal("0"):
            return (
                _make_reject(
                    f"Invalid target_price {target_price} for {norm_side} entry {entry_price}",
                    extra={
                        "entry_price": str(entry_price),
                        "stop_loss": str(stop_loss),
                        "target_price": str(target_price),
                    },
                ),
                False,
                None,
                updated_peak,
            )

        rr = _q2(reward_per_share / risk_per_share)
        if rr < min_rr_limit:
            return (
                _make_reject(
                    f"Reward-to-Risk {rr} below minimum {min_rr_limit} "
                    f"({active_regime.regime} regime)",
                    reward_to_risk=rr,
                    extra={
                        "entry_price": str(entry_price),
                        "stop_loss": str(stop_loss),
                        "target_price": str(target_price),
                        "reward_to_risk": str(rr),
                    },
                ),
                False,
                None,
                updated_peak,
            )

        # 7. Deterministic sizing scaled by VIX risk_multiplier & capped at 20% alloc
        risk_budget = _q2(equity * MAX_RISK_PER_TRADE_PCT * active_regime.risk_multiplier)
        max_alloc = _q2(equity * MAX_ALLOCATION_PCT)

        qty_by_risk = int(
            (risk_budget / abs(entry_price - stop_loss)).to_integral_value(rounding=ROUND_FLOOR)
        )
        qty_by_alloc = int(
            (max_alloc / entry_price).to_integral_value(rounding=ROUND_FLOOR)
        )
        qty = min(qty_by_risk, qty_by_alloc)

        if qty < 1:
            return (
                _make_reject(
                    f"Computed qty={qty} < 1 (qty_by_risk={qty_by_risk}, "
                    f"qty_by_alloc={qty_by_alloc})",
                    reward_to_risk=rr,
                    extra={
                        "equity": str(equity),
                        "risk_budget": str(risk_budget),
                        "max_alloc": str(max_alloc),
                        "qty_by_risk": qty_by_risk,
                        "qty_by_alloc": qty_by_alloc,
                    },
                ),
                False,
                None,
                updated_peak,
            )

        turnover = _q2(entry_price * Decimal(qty))

        # 8. Sector notional exposure cap (max 35% of current equity)
        existing_sector_notional = sum(
            (p_entry * Decimal(p_qty) for _, p_qty, p_entry, _ in sector_positions),
            Decimal("0.00"),
        )
        projected_sector_notional = _q2(existing_sector_notional + turnover)
        max_sector_notional = _q2(equity * MAX_SECTOR_EXPOSURE_PCT)
        if projected_sector_notional > max_sector_notional:
            return (
                _make_reject(
                    f"Sector exposure cap exceeded for {sector}: "
                    f"{projected_sector_notional} > {max_sector_notional} (35% of equity)",
                    reward_to_risk=rr,
                    extra={
                        "existing_sector_notional": str(_q2(existing_sector_notional)),
                        "new_turnover": str(turnover),
                        "projected_sector_notional": str(projected_sector_notional),
                        "max_sector_notional": str(max_sector_notional),
                    },
                ),
                False,
                None,
                updated_peak,
            )

        charges = estimate_nse_charges(
            turnover=turnover,
            side="BUY" if norm_side == "LONG" else "SELL",
            segment=segment,
            slippage_bps=slippage_bps,
        )

        required_cash = _q2(turnover + charges.total_charges)
        if norm_side == "LONG" and required_cash > state["cash_balance"]:
            return (
                _make_reject(
                    f"Insufficient cash balance ({state['cash_balance']}) "
                    f"for required {required_cash}",
                    reward_to_risk=rr,
                    extra={
                        "cash_balance": str(state["cash_balance"]),
                        "required_cash": str(required_cash),
                        "qty": qty,
                    },
                ),
                False,
                None,
                updated_peak,
            )

        # 8. Rolling 60-day Pairwise Correlation & Portfolio Beta guards
        cb_returns = returns_by_symbol
        cb_bench = bench_returns
        if cb_returns is None and open_positions:
            cb_returns = {
                s: load_daily_returns_from_csv(s)
                for s in ({sym} | {p[0].upper() for p in open_positions})
            }
        if cb_bench is None and open_positions:
            cb_bench = load_daily_returns_from_csv("^NSEI")
        cb_metrics: dict[str, Any] = {}
        if cb_returns is not None or cb_bench is not None:
            rej_code, rej_reason, cb_metrics = evaluate_portfolio_corr_and_beta(
                candidate_symbol=sym,
                candidate_notional=turnover,
                open_positions=open_positions,
                equity=equity,
                vix_regime=active_regime.regime,
                returns_by_symbol=cb_returns or {},
                bench_returns=cb_bench or {},
            )
            if rej_code is not None:
                return (
                    _make_reject(rej_reason, reward_to_risk=rr, extra=cb_metrics),
                    False,
                    None,
                    updated_peak,
                )

        details = {
            "equity": str(equity),
            "sector": sector,
            "vix_regime": active_regime.regime,
            "vix_value": (
                str(active_regime.vix_value) if active_regime.vix_value is not None else None
            ),
            "vix_source": active_regime.source,
            "risk_multiplier": str(active_regime.risk_multiplier),
            "min_rr": str(active_regime.min_rr),
            "risk_budget": str(risk_budget),
            "max_alloc": str(max_alloc),
            "qty_by_risk": qty_by_risk,
            "qty_by_alloc": qty_by_alloc,
            "qty": qty,
            "turnover": str(turnover),
            "reward_to_risk": str(rr),
            "entry_fees": str(charges.total_charges),
            "fee_breakdown": {
                "segment": charges.segment,
                "slippage": str(charges.slippage),
                "brokerage": str(charges.brokerage),
                "stt": str(charges.stt),
                "exchange_fee": str(charges.exchange_fee),
                "sebi_fee": str(charges.sebi_fee),
                "stamp_duty": str(charges.stamp_duty),
                "gst": str(charges.gst),
            },
            **cb_metrics,
        }
        return (
            RiskDecision(
                approved=True,
                symbol=sym,
                side=norm_side,
                sector=sector,
                qty=qty,
                reason="Passed all Risk Cage invariants",
                reward_to_risk=rr,
                estimated_charges=charges,
                vix_regime=active_regime.regime,
                vix_value=active_regime.vix_value,
                details=details,
            ),
            False,
            None,
            updated_peak,
        )

    def evaluate(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: Decimal,
        stop_loss: Decimal,
        target_price: Decimal,
        current_equity: Optional[Decimal] = None,
        slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS,
        segment: str = "DELIVERY",
    ) -> RiskDecision:
        """Evaluate a trade proposal against PostgreSQL state and log to risk_events."""
        with psycopg.connect(self._db_dsn) as conn:
            state, open_positions = self._get_state_and_open(conn)
            decision, latch_ks, latch_reason, updated_peak = self.evaluate_against_state(
                symbol=symbol,
                side=side,
                entry_price=entry_price,
                stop_loss=stop_loss,
                target_price=target_price,
                state=state,
                open_positions=open_positions,
                current_equity=current_equity,
                slippage_bps=slippage_bps,
                segment=segment,
            )
            with conn.cursor() as cur:
                if latch_ks:
                    cur.execute(
                        """
                        UPDATE paper_portfolio_state
                        SET kill_switch_active = TRUE,
                            kill_switch_reason = %s,
                            kill_switch_at = %s
                        WHERE id = 1
                        """,
                        (latch_reason, datetime.now(IST)),
                    )
                elif updated_peak is not None:
                    cur.execute(
                        "UPDATE paper_portfolio_state SET daily_peak_equity = %s WHERE id = 1",
                        (updated_peak,),
                    )
            self._log_event(
                conn,
                symbol=decision.symbol,
                action=decision.side,
                decision="APPROVED" if decision.approved else "REJECTED",
                reason=decision.reason,
                details=decision.details,
            )
            conn.commit()
            return decision


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic Risk Cage CLI.")
    parser.add_argument(
        "--reset-kill-switch",
        action="store_true",
        help="Explicitly reset the persisted daily drawdown kill switch.",
    )
    args = parser.parse_args()

    cage = RiskCage()
    if args.reset_kill_switch:
        cage.reset_kill_switch()
        print("Kill switch reset cleanly.")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
