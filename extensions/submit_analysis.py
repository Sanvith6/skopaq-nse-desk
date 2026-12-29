"""Bridge accepting Antigravity's structured JSON debate output into HITL paper_proposals."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional

import psycopg

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.approval_cli import enqueue_proposal  # noqa: E402
from extensions.regime_guard import VixRegime  # noqa: E402
from extensions.risk_cage import DEFAULT_DB_DSN, estimate_nse_charges  # noqa: E402

TWO_DP = Decimal("0.01")

REPORTS_DIR = REPO_ROOT / "reports"
REQUIRED_PROPOSAL_KEYS = (
    "symbol",
    "side",
    "proposed_entry",
    "stop_loss",
    "target_price",
    "conviction",
    "bull_case",
    "bear_case",
    "citations",
)


def validate_submission(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValueError("Top-level submission payload must be a JSON object.")
    trade_date = str(
        payload.get("trade_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ).strip()
    proposals = payload.get("proposals")
    if not isinstance(proposals, list):
        raise ValueError("Field 'proposals' must be a JSON list.")
    validated: list[dict[str, Any]] = []
    for idx, prop in enumerate(proposals):
        if not isinstance(prop, dict):
            raise ValueError(f"Proposal #{idx} must be a JSON object.")
        for key in REQUIRED_PROPOSAL_KEYS:
            if key not in prop:
                raise ValueError(f"Proposal #{idx} missing required field {key!r}.")
        side = str(prop["side"]).strip().upper()
        if side in ("BUY", "LONG"):
            norm_side = "LONG"
        elif side in ("SELL", "SHORT"):
            norm_side = "SHORT"
        else:
            raise ValueError(f"Proposal #{idx} invalid side={prop['side']!r}.")
        validated.append(
            {
                "symbol": str(prop["symbol"]).strip().upper(),
                "side": norm_side,
                "proposed_entry": Decimal(str(prop["proposed_entry"])),
                "stop_loss": Decimal(str(prop["stop_loss"])),
                "target_price": Decimal(str(prop["target_price"])),
                "conviction": str(prop["conviction"]).strip().upper(),
                "bull_case": str(prop["bull_case"]).strip(),
                "bear_case": str(prop["bear_case"]).strip(),
                "citations": list(prop["citations"]),
            }
        )
    return trade_date, validated


def submit_analysis_payload(
    payload: dict[str, Any],
    *,
    db_dsn: Optional[str] = None,
    regime_override: Optional[VixRegime] = None,
    reports_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Validate, render brief Markdown, run RiskCage, and queue PENDING proposals."""
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    rdir = reports_dir or REPORTS_DIR
    trade_date, proposals = validate_submission(payload)

    outcomes: list[dict[str, Any]] = []
    md_lines = [
        f"# Daily Research Brief — {trade_date} (Antigravity Brain)",
        "",
        f"- **Generated (UTC):** `{datetime.now(timezone.utc).isoformat()}`",
        "- **Mode:** `PAPER / HITL APPROVAL REQUIRED`",
        "",
    ]

    for p in proposals:
        thesis = {
            "trade_date": trade_date,
            "conviction": p["conviction"],
            "bull_case": p["bull_case"],
            "bear_case": p["bear_case"],
            "citations": p["citations"],
        }
        ok, prop_id, msg = enqueue_proposal(
            symbol=p["symbol"],
            side=p["side"],
            entry_price=p["proposed_entry"],
            stop_loss=p["stop_loss"],
            target_price=p["target_price"],
            thesis_snapshot=thesis,
            db_dsn=dsn,
            regime_override=regime_override,
        )
        status = "PENDING_APPROVAL" if ok else "REJECTED_BY_RISKCAGE"
        outcomes.append(
            {
                "symbol": p["symbol"],
                "status": status,
                "proposal_id": prop_id,
                "message": msg,
            }
        )
        qty = 0
        if ok and prop_id is not None:
            try:
                with psycopg.connect(dsn, connect_timeout=3) as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT qty FROM paper_proposals WHERE id = %s",
                            (prop_id,),
                        )
                        row = cur.fetchone()
                        if row:
                            qty = int(row[0])
            except Exception:
                qty = 0
        entry_p: Decimal = p["proposed_entry"]
        stop_p: Decimal = p["stop_loss"]
        tgt_p: Decimal = p["target_price"]
        q_dec = Decimal(qty)
        capital_used = (entry_p * q_dec).quantize(TWO_DP, rounding=ROUND_HALF_UP)
        worst_loss = (abs(entry_p - stop_p) * q_dec).quantize(TWO_DP, rounding=ROUND_HALF_UP)
        expected_gain = (abs(tgt_p - entry_p) * q_dec).quantize(TWO_DP, rounding=ROUND_HALF_UP)
        est_fees = Decimal("0.00")
        if qty > 0:
            buy_c = estimate_nse_charges(capital_used, "BUY", segment="DELIVERY").total_charges
            sell_c = estimate_nse_charges(
                (tgt_p * q_dec).quantize(TWO_DP, rounding=ROUND_HALF_UP),
                "SELL",
                segment="DELIVERY",
            ).total_charges
            est_fees = (buy_c + sell_c).quantize(TWO_DP, rounding=ROUND_HALF_UP)

        md_lines.extend(
            [
                f"## {p['symbol']} ({p['side']}) — `{status}`",
                f"- **Conviction:** `{p['conviction']}`",
                f"- **Why This Setup Looks Good (Bull Case):** {p['bull_case']}",
                f"- **What Could Go Wrong (Bear Case & Event Risk):** {p['bear_case']}",
                f"- **Citations:** {', '.join(str(c) for c in p['citations']) or 'None'}",
                f"- **RiskCage Decision:** {msg}",
                "",
                "### Exact Rupee Risk Card",
                "| Metric | Value |",
                "|---|---:|",
                f"| Entry Price | ₹{entry_p:.2f} |",
                f"| Stop-Loss Price | ₹{stop_p:.2f} |",
                f"| Target Price | ₹{tgt_p:.2f} |",
                f"| Share Qty | {qty} |",
                f"| Total Capital Used (₹) | ₹{capital_used:.2f} |",
                f"| **Worst-Case Loss if Wrong (₹)** | ₹{worst_loss:.2f} |",
                f"| **Expected Gain if Right (₹)** | ₹{expected_gain:.2f} |",
                f"| Estimated 2026 Indian Taxes + Charges (₹) | ₹{est_fees:.2f} |",
                "",
            ]
        )

    rdir.mkdir(parents=True, exist_ok=True)
    brief_path = rdir / f"brief_{trade_date}.md"
    brief_path.write_text("\n".join(md_lines), encoding="utf-8")
    return {"trade_date": trade_date, "brief_path": str(brief_path), "outcomes": outcomes}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Submit Antigravity structured JSON debate through RiskCage into paper_proposals."
        )
    )
    parser.add_argument("--input", type=Path, required=True, help="Path to structured JSON file.")
    args = parser.parse_args(argv)

    payload = json.loads(args.input.read_text(encoding="utf-8"))
    result = submit_analysis_payload(payload)
    print(f"Brief written: {result['brief_path']}")
    for out in result["outcomes"]:
        print(f"  {out['symbol']} | {out['status']} | {out['message']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
