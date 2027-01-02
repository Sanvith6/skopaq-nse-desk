"""Human-in-the-Loop (HITL) approval queue CLI for paper_proposals."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.regime_guard import VixRegime  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN, RiskCage  # noqa: E402
from extensions.shadow_broker import ShadowBroker  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
TWO_DP = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def default_expiry_ist(now: Optional[datetime] = None) -> datetime:
    """Default expiry: 3:15 PM IST same day (or next weekday if already past)."""
    cur = (now or datetime.now(IST)).astimezone(IST)
    target = datetime.combine(cur.date(), time(15, 15), tzinfo=IST)
    if target <= cur:
        target = target + timedelta(days=1)
        while target.weekday() >= 5:
            target = target + timedelta(days=1)
    return target.astimezone(timezone.utc)


def enqueue_proposal(
    *,
    symbol: str,
    side: str,
    entry_price: Decimal,
    stop_loss: Decimal,
    target_price: Decimal,
    thesis_snapshot: dict[str, Any],
    db_dsn: Optional[str] = None,
    expires_at: Optional[datetime] = None,
    regime_override: Optional[VixRegime] = None,
) -> tuple[bool, Optional[int], str]:
    """Run RiskCage check; if approved, enqueue PENDING proposal in paper_proposals."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    cage = RiskCage(db_dsn=dsn, regime_override=regime_override)
    decision = cage.evaluate(
        symbol=symbol,
        side=side,
        entry_price=entry_price,
        stop_loss=stop_loss,
        target_price=target_price,
    )
    if not decision.approved:
        return False, None, decision.reason

    risk_inr = _q2(abs(entry_price - stop_loss) * Decimal(decision.qty))
    exp_ts = expires_at or default_expiry_ist()
    enriched_thesis = {
        **thesis_snapshot,
        "sector": decision.sector,
        "vix_regime": decision.vix_regime,
        "vix_value": str(decision.vix_value) if decision.vix_value is not None else None,
    }

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO paper_proposals (
                    symbol, sector, side, proposed_entry, stop_loss, target_price,
                    qty, risk_inr, vix_regime, status, expires_at, thesis_snapshot
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, %s)
                RETURNING id
                """,
                (
                    decision.symbol,
                    decision.sector,
                    decision.side,
                    _q2(entry_price),
                    _q2(stop_loss),
                    _q2(target_price),
                    decision.qty,
                    risk_inr,
                    decision.vix_regime,
                    exp_ts,
                    Jsonb(enriched_thesis),
                ),
            )
            prop_id = int(cur.fetchone()[0])
        conn.commit()
    return True, prop_id, f"Enqueued PENDING proposal #{prop_id}"


def list_pending_proposals(db_dsn: Optional[str] = None) -> list[dict[str, Any]]:
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, symbol, sector, side, proposed_entry, stop_loss, target_price,
                       qty, risk_inr, vix_regime, status, expires_at, thesis_snapshot
                FROM paper_proposals
                WHERE status = 'PENDING'
                ORDER BY created_at ASC, id ASC
                """
            )
            rows = cur.fetchall()
    return [
        {
            "id": int(r[0]),
            "symbol": r[1],
            "sector": r[2],
            "side": r[3],
            "proposed_entry": str(r[4]),
            "stop_loss": str(r[5]),
            "target_price": str(r[6]),
            "qty": int(r[7]),
            "risk_inr": str(r[8]),
            "vix_regime": r[9],
            "status": r[10],
            "expires_at": r[11].isoformat() if r[11] else "",
            "thesis_snapshot": r[12] if isinstance(r[12], dict) else {},
        }
        for r in rows
    ]


def _is_nse_live_hours(now_ist: Optional[datetime] = None) -> bool:
    cur = now_ist or datetime.now(IST)
    if cur.weekday() >= 5:
        return False
    mins = cur.hour * 60 + cur.minute
    return (9 * 60 + 15) <= mins <= (15 * 60 + 30)


def _lookup_reference_price(symbol: str) -> tuple[Optional[Decimal], str]:
    """Return latest completed EOD close from local CSV cache without crashing."""
    hist_dir = Path(__file__).resolve().parent.parent / "data" / "historical"
    matches = sorted(hist_dir.glob(f"{symbol.strip().upper()}_*.csv")) if hist_dir.exists() else []
    if not matches:
        return None, "NO_REFERENCE_PRICE"
    try:
        lines = matches[-1].read_text(encoding="utf-8").strip().splitlines()
        if len(lines) < 2:
            return None, "NO_REFERENCE_PRICE"
        cols = lines[-1].split(",")
        val = Decimal(cols[4]).quantize(Decimal("0.01"))
        tag = "LIVE_MARKET_CACHE" if _is_nse_live_hours() else "AFTER_HOURS_CLOSE_REFERENCE"
        return val, tag
    except Exception:
        return None, "NO_REFERENCE_PRICE"


def approve_proposal(
    proposal_id: int,
    *,
    note: str = "",
    live_price: Optional[Decimal] = None,
    db_dsn: Optional[str] = None,
    regime_override: Optional[VixRegime] = None,
) -> tuple[bool, Optional[int], str]:
    """Atomically re-run RiskCage, mark APPROVED, and open paper_positions row."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    cage = RiskCage(db_dsn=dsn, regime_override=regime_override)
    now_utc = datetime.now(timezone.utc)

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, symbol, sector, side, proposed_entry, stop_loss, target_price,
                       status, expires_at, thesis_snapshot
                FROM paper_proposals
                WHERE id = %s
                FOR UPDATE
                """,
                (proposal_id,),
            )
            row = cur.fetchone()
            if row is None:
                return False, None, f"Proposal #{proposal_id} not found."

            _pid, sym, _sector, side, entry, stop, target, status, expires_at, thesis = row
            if status != "PENDING":
                return False, None, f"Proposal #{proposal_id} is already {status}."

            exp_ts = (
                expires_at.replace(tzinfo=timezone.utc)
                if expires_at.tzinfo is None
                else expires_at
            )
            if exp_ts <= now_utc:
                cur.execute(
                    """
                    UPDATE paper_proposals
                    SET status = 'EXPIRED', decided_at = %s,
                        decision_note = 'Auto-expired on approval attempt'
                    WHERE id = %s
                    """,
                    (now_utc, proposal_id),
                )
                conn.commit()
                return False, None, f"Proposal #{proposal_id} has expired."

            # Pre-open gap-chase & stop-breach guard
            from extensions.risk_cage import evaluate_entry_gap

            ref_price = live_price
            ref_tag = "MANUAL_LIVE_PRICE"
            if ref_price is None:
                ref_price, ref_tag = _lookup_reference_price(sym)

            if ref_price is not None:
                gap_ok, gap_code, gap_details = evaluate_entry_gap(
                    entry,
                    stop,
                    target,
                    ref_price,
                    min_rr=cage.regime.min_rr,
                    side=side,
                )
                gap_details["price_reference"] = ref_tag
                if not gap_ok:
                    cage._log_event(
                        conn,
                        symbol=sym,
                        action=side,
                        decision="REJECTED",
                        reason=f"[HITL #{proposal_id}] {gap_code}",
                        details=gap_details,
                    )
                    cur.execute(
                        """
                        UPDATE paper_proposals
                        SET status = 'REJECTED', decided_at = %s, decision_note = %s
                        WHERE id = %s
                        """,
                        (now_utc, f"{gap_code}: {gap_details}", proposal_id),
                    )
                    conn.commit()
                    return (
                        False,
                        None,
                        f"Gap guard blocked proposal #{proposal_id}: {gap_code} "
                        f"(gap={gap_details.get('gap_pct')}%, "
                        f"live_rr={gap_details.get('live_rr')}, ref={ref_tag})",
                    )

            # Load state & open positions inside the SAME transaction
            state, open_positions = cage._get_state_and_open(conn)
            decision, latch_ks, latch_reason, updated_peak = cage.evaluate_against_state(
                symbol=sym,
                side=side,
                entry_price=entry,
                stop_loss=stop,
                target_price=target,
                state=state,
                open_positions=open_positions,
            )

            if latch_ks:
                cur.execute(
                    """
                    UPDATE paper_portfolio_state
                    SET kill_switch_active = TRUE, kill_switch_reason = %s, kill_switch_at = %s
                    WHERE id = 1
                    """,
                    (latch_reason, datetime.now(IST)),
                )
            elif updated_peak is not None:
                cur.execute(
                    "UPDATE paper_portfolio_state SET daily_peak_equity = %s WHERE id = 1",
                    (updated_peak,),
                )

            cage._log_event(
                conn,
                symbol=decision.symbol,
                action=decision.side,
                decision="APPROVED" if decision.approved else "REJECTED",
                reason=f"[HITL #{proposal_id}] {decision.reason}",
                details=decision.details,
            )

            if not decision.approved or decision.estimated_charges is None:
                cur.execute(
                    """
                    UPDATE paper_proposals
                    SET status = 'REJECTED', decided_at = %s, decision_note = %s
                    WHERE id = %s
                    """,
                    (now_utc, f"RiskCage rejected on approve: {decision.reason}", proposal_id),
                )
                conn.commit()
                return False, None, f"RiskCage rejected proposal #{proposal_id}: {decision.reason}"

            entry_fees = decision.estimated_charges.total_charges
            notional = _q2(entry * Decimal(decision.qty))
            cash_delta = -(notional + entry_fees) if decision.side == "LONG" else -entry_fees
            enriched_thesis = {
                **(thesis if isinstance(thesis, dict) else {}),
                "proposal_id": proposal_id,
                "approval_note": note,
                "sector": decision.sector,
                "vix_regime": decision.vix_regime,
                "vix_value": str(decision.vix_value) if decision.vix_value is not None else None,
            }

            cur.execute(
                """
                INSERT INTO paper_positions (
                    symbol, sector, side, qty, entry_price, stop_loss, target_price,
                    status, opened_at, entry_fees, thesis_snapshot
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'OPEN', %s, %s, %s)
                RETURNING id
                """,
                (
                    decision.symbol,
                    decision.sector,
                    decision.side,
                    decision.qty,
                    _q2(entry),
                    _q2(stop),
                    _q2(target),
                    now_utc,
                    entry_fees,
                    Jsonb(enriched_thesis),
                ),
            )
            position_id = int(cur.fetchone()[0])

            cur.execute(
                "UPDATE paper_portfolio_state SET cash_balance = cash_balance + %s WHERE id = 1",
                (cash_delta,),
            )
            cur.execute(
                """
                UPDATE paper_proposals
                SET status = 'APPROVED', decided_at = %s, decision_note = %s
                WHERE id = %s
                """,
                (now_utc, note or f"Approved -> position #{position_id}", proposal_id),
            )

            # Record broker-ready LIMIT payload in tamper-evident SHADOW audit log
            shadow = ShadowBroker(db_dsn=dsn)
            shadow.record_shadow_order_in_tx(
                conn,
                proposal_id=proposal_id,
                symbol=decision.symbol,
                side=decision.side,
                qty=decision.qty,
                reference_ltp=_q2(entry),
                order_type="LIMIT",
            )
        conn.commit()

    return True, position_id, f"Approved proposal #{proposal_id} -> position #{position_id}"


def reject_proposal(
    proposal_id: int,
    *,
    note: str,
    db_dsn: Optional[str] = None,
) -> tuple[bool, str]:
    """Mark a PENDING proposal REJECTED and log to risk_events."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    now_utc = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT symbol, side, status FROM paper_proposals WHERE id = %s FOR UPDATE",
                (proposal_id,),
            )
            row = cur.fetchone()
            if row is None:
                return False, f"Proposal #{proposal_id} not found."
            sym, side, status = row
            if status != "PENDING":
                return False, f"Proposal #{proposal_id} is already {status}."

            cur.execute(
                """
                UPDATE paper_proposals
                SET status = 'REJECTED', decided_at = %s, decision_note = %s
                WHERE id = %s
                """,
                (now_utc, note, proposal_id),
            )
            cur.execute(
                """
                INSERT INTO risk_events (symbol, action, decision, reason, details)
                VALUES (%s, %s, 'REJECTED', %s, %s)
                """,
                (
                    sym,
                    side,
                    f"[HITL #{proposal_id}] Manually rejected: {note}",
                    Jsonb({"proposal_id": proposal_id, "note": note}),
                ),
            )
        conn.commit()
    return True, f"Rejected proposal #{proposal_id}."


def expire_stale_proposals(db_dsn: Optional[str] = None) -> int:
    """Auto-expire all PENDING proposals past expires_at."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    now_utc = datetime.now(timezone.utc)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE paper_proposals
                SET status = 'EXPIRED',
                    decided_at = %s,
                    decision_note = COALESCE(decision_note, 'Expired past expires_at')
                WHERE status = 'PENDING'
                  AND expires_at <= %s
                """,
                (now_utc, now_utc),
            )
            expired_count = cur.rowcount
        conn.commit()
    return expired_count


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="HITL approval queue CLI.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List all PENDING proposals.")

    p_app = sub.add_parser("approve", help="Approve a PENDING proposal atomically.")
    p_app.add_argument("proposal_id", type=int)
    p_app.add_argument("--note", type=str, default="")
    p_app.add_argument(
        "--live-price",
        type=str,
        default=None,
        help="Optional live market price for pre-open gap-chase & R:R check.",
    )

    p_rej = sub.add_parser("reject", help="Reject a PENDING proposal.")
    p_rej.add_argument("proposal_id", type=int)
    p_rej.add_argument("--note", type=str, required=True)

    sub.add_parser("expire", help="Expire stale PENDING proposals.")

    args = parser.parse_args(argv)

    if args.cmd == "list":
        items = list_pending_proposals()
        if not items:
            print("No PENDING proposals.")
            return 0
        for p in items:
            thesis = p["thesis_snapshot"]
            print(
                f"#{p['id']} | {p['symbol']} ({p['sector']}) {p['side']} | "
                f"Entry={p['proposed_entry']} SL={p['stop_loss']} TGT={p['target_price']} "
                f"Qty={p['qty']} RiskINR={p['risk_inr']} VIX={p['vix_regime']} | "
                f"Expires={p['expires_at']}"
            )
            if thesis.get("bull_case"):
                print(f"   Bull: {str(thesis['bull_case'])[:140]}")
            if thesis.get("bear_case"):
                print(f"   Bear: {str(thesis['bear_case'])[:140]}")
        return 0

    if args.cmd == "approve":
        lp = Decimal(args.live_price) if args.live_price is not None else None
        ok, _pos_id, msg = approve_proposal(args.proposal_id, note=args.note, live_price=lp)
        print(msg)
        return 0 if ok else 1

    if args.cmd == "reject":
        ok, msg = reject_proposal(args.proposal_id, note=args.note)
        print(msg)
        return 0 if ok else 1

    count = expire_stale_proposals()
    print(f"Expired {count} stale proposal(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
