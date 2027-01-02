"""Read-only local observability dashboard (FastAPI + self-contained HTML).

Reuses FastAPI & Uvicorn already installed in .venv — zero extra dependencies.
Every PostgreSQL query runs strictly read-only.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from extensions.graduation_gate import evaluate_graduation  # noqa: E402
from extensions.regime_guard import get_current_regime

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
WFA_JSON_PATH = Path(__file__).resolve().parent.parent / "reports" / "wfa_latest.json"
ATTR_JSON_PATH = (
    Path(__file__).resolve().parent.parent / "reports" / "weekly_attribution_latest.json"
)
DRIFT_JSON_PATH = (
    Path(__file__).resolve().parent.parent / "reports" / "drift_status_latest.json"
)
TWO_DP = Decimal("0.01")

app = FastAPI(title="SkopaqTrader Paper Soak Dashboard", docs_url=None, redoc_url=None)


def _db_dsn() -> str:
    return os.environ.get("DB_DSN", DEFAULT_DB_DSN)


def _q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _d(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.00")
    return value if isinstance(value, Decimal) else Decimal(str(value))


def fetch_dashboard_snapshot() -> dict[str, Any]:
    """Fetch complete read-only observability snapshot from PostgreSQL."""
    now_utc = datetime.now(timezone.utc)
    with psycopg.connect(_db_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")

            # Portfolio state
            cur.execute(
                """
                SELECT starting_capital, cash_balance, daily_peak_equity,
                       kill_switch_active, kill_switch_reason, kill_switch_at
                FROM paper_portfolio_state
                WHERE id = 1
                """
            )
            st = cur.fetchone()
            starting_capital = _d(st[0]) if st else Decimal("500000.00")
            cash_balance = _d(st[1]) if st else Decimal("500000.00")
            peak_equity = _d(st[2]) if st else starting_capital
            ks_active = bool(st[3]) if st else False
            ks_reason = st[4] if st else None
            ks_at = st[5].isoformat() if (st and st[5]) else None

            # Open positions
            cur.execute(
                """
                SELECT id, symbol, sector, side, qty, entry_price, stop_loss, target_price,
                       opened_at, entry_fees
                FROM paper_positions
                WHERE status = 'OPEN'
                ORDER BY opened_at DESC, id DESC
                """
            )
            open_rows = cur.fetchall()
            open_positions: list[dict[str, Any]] = []
            open_value = Decimal("0.00")
            sector_notional: dict[str, Decimal] = {}
            sector_counts: dict[str, int] = {}
            for pid, sym, sector, side, qty, entry, sl, tgt, opened_at, e_fees in open_rows:
                entry_d, sl_d, tgt_d = _d(entry), _d(sl), _d(tgt)
                pos_val = entry_d * Decimal(int(qty))
                open_value += pos_val
                sec = str(sector or "UNKNOWN").upper()
                sector_notional[sec] = sector_notional.get(sec, Decimal("0.00")) + pos_val
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
                dist_sl_pct = (
                    _q2((abs(entry_d - sl_d) / entry_d) * Decimal("100"))
                    if entry_d > 0
                    else Decimal("0.00")
                )
                dist_tgt_pct = (
                    _q2((abs(tgt_d - entry_d) / entry_d) * Decimal("100"))
                    if entry_d > 0
                    else Decimal("0.00")
                )
                open_positions.append(
                    {
                        "id": int(pid),
                        "symbol": sym,
                        "sector": sec,
                        "side": side,
                        "qty": int(qty),
                        "entry_price": str(_q2(entry_d)),
                        "stop_loss": str(_q2(sl_d)),
                        "target_price": str(_q2(tgt_d)),
                        "dist_to_stop_pct": str(dist_sl_pct),
                        "dist_to_target_pct": str(dist_tgt_pct),
                        "entry_fees": str(_q2(_d(e_fees))),
                        "opened_at": opened_at.isoformat() if opened_at else "",
                    }
                )

            # Closed positions
            cur.execute(
                """
                SELECT id, symbol, side, qty, entry_price, exit_price, exit_reason,
                       entry_fees, exit_fees, net_pnl, closed_at
                FROM paper_positions
                WHERE status = 'CLOSED'
                ORDER BY closed_at DESC NULLS LAST, id DESC
                LIMIT 200
                """
            )
            closed_rows = cur.fetchall()
            closed_positions: list[dict[str, Any]] = []
            wins = 0
            gross_wins = Decimal("0.00")
            gross_losses = Decimal("0.00")
            total_net_pnl = Decimal("0.00")
            for pid, sym, side, qty, ep, xp, reason, ef, xf, pnl, closed_at in closed_rows:
                pnl_d = _d(pnl)
                total_net_pnl += pnl_d
                if pnl_d > 0:
                    wins += 1
                    gross_wins += pnl_d
                elif pnl_d < 0:
                    gross_losses += abs(pnl_d)
                closed_positions.append(
                    {
                        "id": int(pid),
                        "symbol": sym,
                        "side": side,
                        "qty": int(qty),
                        "entry_price": str(_q2(_d(ep))),
                        "exit_price": str(_q2(_d(xp))),
                        "exit_reason": reason or "",
                        "total_fees": str(_q2(_d(ef) + _d(xf))),
                        "net_pnl": str(_q2(pnl_d)),
                        "closed_at": closed_at.isoformat() if closed_at else "",
                    }
                )

            # Recent paper proposals (HITL queue)
            cur.execute(
                """
                SELECT id, symbol, sector, side, proposed_entry, stop_loss, target_price,
                       qty, risk_inr, vix_regime, status, expires_at
                FROM paper_proposals
                ORDER BY
                    CASE WHEN status = 'PENDING' THEN 0 ELSE 1 END,
                    created_at DESC,
                    id DESC
                LIMIT 50
                """
            )
            proposals = [
                {
                    "id": int(r[0]),
                    "symbol": r[1],
                    "sector": r[2],
                    "side": r[3],
                    "proposed_entry": str(_q2(_d(r[4]))),
                    "stop_loss": str(_q2(_d(r[5]))),
                    "target_price": str(_q2(_d(r[6]))),
                    "qty": int(r[7]),
                    "risk_inr": str(_q2(_d(r[8]))),
                    "vix_regime": r[9],
                    "status": r[10],
                    "expires_at": r[11].isoformat() if r[11] else "",
                }
                for r in cur.fetchall()
            ]

            # Recent risk events
            cur.execute(
                """
                SELECT id, symbol, action, decision, reason, created_at
                FROM risk_events
                ORDER BY id DESC
                LIMIT 50
                """
            )
            risk_events = [
                {
                    "id": int(r[0]),
                    "symbol": r[1] or "",
                    "action": r[2] or "",
                    "decision": r[3],
                    "reason": r[4],
                    "created_at": r[5].isoformat() if r[5] else "",
                }
                for r in cur.fetchall()
            ]

            # Job heartbeats
            cur.execute(
                """
                SELECT job_name, last_started_at, last_succeeded_at, last_status, duration_ms
                FROM job_heartbeats
                ORDER BY job_name ASC
                """
            )
            heartbeats = [
                {
                    "job_name": r[0],
                    "last_started_at": r[1].isoformat() if r[1] else "",
                    "last_succeeded_at": r[2].isoformat() if r[2] else "",
                    "last_status": r[3],
                    "duration_ms": int(r[4]) if r[4] is not None else None,
                }
                for r in cur.fetchall()
            ]

            # Data lake health: XBRL financials
            cur.execute(
                """
                SELECT symbol, COUNT(*), MAX(period_end)
                FROM quarterly_financials
                GROUP BY symbol
                ORDER BY symbol ASC
                """
            )
            xbrl_health = [
                {
                    "symbol": r[0],
                    "quarter_count": int(r[1]),
                    "latest_period_end": r[2].isoformat() if r[2] else "",
                }
                for r in cur.fetchall()
            ]

            # Data lake health: catalyst freshness
            cur.execute(
                """
                SELECT symbol, COUNT(*), MAX(fetched_at)
                FROM catalyst_events
                GROUP BY symbol
                ORDER BY MAX(fetched_at) DESC
                """
            )
            catalyst_health: list[dict[str, Any]] = []
            for sym, cnt, latest_fetch in cur.fetchall():
                if latest_fetch is not None:
                    if latest_fetch.tzinfo is None:
                        latest_fetch = latest_fetch.replace(tzinfo=timezone.utc)
                    age_hrs = Decimal(str((now_utc - latest_fetch).total_seconds())) / Decimal(
                        "3600"
                    )
                    age_str = str(_q2(age_hrs))
                    latest_str = latest_fetch.isoformat()
                else:
                    age_str = "N/A"
                    latest_str = ""
                catalyst_health.append(
                    {
                        "symbol": sym,
                        "count": int(cnt),
                        "latest_fetched_at": latest_str,
                        "age_hours": age_str,
                    }
                )

            # Reflections joined with original thesis snapshot
            cur.execute(
                """
                SELECT r.position_id, r.symbol, r.outcome, r.net_pnl, r.holding_days,
                       r.what_worked, r.what_failed, r.lesson_rule, r.regime_tag,
                       r.created_at, p.thesis_snapshot
                FROM trade_reflections r
                JOIN paper_positions p ON p.id = r.position_id
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT 100
                """
            )
            reflections = [
                {
                    "position_id": int(r[0]),
                    "symbol": r[1],
                    "outcome": r[2],
                    "net_pnl": str(_q2(_d(r[3]))),
                    "holding_days": int(r[4]),
                    "what_worked": r[5],
                    "what_failed": r[6],
                    "lesson_rule": r[7],
                    "regime_tag": r[8] or "",
                    "created_at": r[9].isoformat() if r[9] else "",
                    "thesis_snapshot": r[10] if isinstance(r[10], dict) else {},
                }
                for r in cur.fetchall()
            ]

    current_equity = _q2(cash_balance + open_value)
    pnl_pct = (
        _q2((total_net_pnl / starting_capital) * Decimal("100"))
        if starting_capital > 0
        else Decimal("0.00")
    )
    max_dd_pct = (
        _q2(max(Decimal("0.00"), ((peak_equity - current_equity) / peak_equity) * Decimal("100")))
        if peak_equity > 0
        else Decimal("0.00")
    )
    total_closed = len(closed_positions)
    win_rate = (
        _q2((Decimal(wins) / Decimal(total_closed)) * Decimal("100"))
        if total_closed > 0
        else Decimal("0.00")
    )
    profit_factor = (
        str(_q2(gross_wins / gross_losses))
        if gross_losses > 0
        else ("INF" if gross_wins > 0 else "0.00")
    )
    # Non-blocking VIX regime lookup: Redis cache only (never call yfinance on /api/snapshot)
    regime = get_current_regime(vix_fetcher=lambda: None)
    sector_exposure = [
        {
            "sector": sec,
            "open_count": sector_counts[sec],
            "notional": str(_q2(notional)),
            "pct_of_equity": str(
                _q2((notional / current_equity) * Decimal("100"))
                if current_equity > 0
                else Decimal("0.00")
            ),
        }
        for sec, notional in sorted(sector_notional.items())
    ]

    wfa_data: Any = None
    if WFA_JSON_PATH.exists():
        try:
            wfa_data = json.loads(WFA_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            wfa_data = None

    attr_data: Any = None
    if ATTR_JSON_PATH.exists():
        try:
            attr_data = json.loads(ATTR_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            attr_data = None

    drift_data: Any = None
    if DRIFT_JSON_PATH.exists():
        try:
            drift_data = json.loads(DRIFT_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            drift_data = None

    try:
        _grad_ok, grad_results = evaluate_graduation(db_dsn=_db_dsn())
        grad_met = sum(1 for r in grad_results if r.passed)
        grad_total = len(grad_results)
    except Exception:
        grad_met, grad_total = 0, 7

    stock_scorecards: list[dict[str, Any]] = []
    market_weather: dict[str, Any] = {
        "nsei_close": None,
        "nsei_bullish_sma200": None,
        "vix_regime": regime.regime,
        "vix_value": str(regime.vix_value) if regime.vix_value is not None else "N/A",
        "pct_above_sma50": None,
        "pct_above_sma200": None,
        "flow_regime_5d": "NO_FLOW_DATA",
        "flow_regime_20d": "NO_FLOW_DATA",
        "universe_name": "N/A",
    }
    concall_counts: dict[str, int] = {}
    try:
        with psycopg.connect(_db_dsn(), connect_timeout=2) as _cc_conn:
            with _cc_conn.cursor() as _cc_cur:
                _cc_cur.execute("SET default_transaction_read_only = on")
                _cc_cur.execute(
                    "SELECT symbol, COUNT(*) FROM concall_documents GROUP BY symbol"
                )
                concall_counts = {str(r[0]).upper(): int(r[1]) for r in _cc_cur.fetchall()}
    except Exception:
        concall_counts = {}

    sector_rotation: dict[str, Any] = {}
    macro_radar: list[dict[str, Any]] = []
    fii_dii_flows: dict[str, Any] = {}
    reports_dir = WFA_JSON_PATH.parent
    packet_files = sorted(
        p
        for p in reports_dir.glob("context_packet_*.json")
        if len(p.stem) == len("context_packet_YYYY-MM-DD")
    ) or sorted(reports_dir.glob("context_packet_*.json"))
    if packet_files:
        try:
            pkt = json.loads(packet_files[-1].read_text(encoding="utf-8"))
            vr = pkt.get("vix_regime") or {}
            nsei_r = vr.get("nsei_regime") or {}
            ub = pkt.get("universe_breadth") or {}
            fl = pkt.get("fii_dii_flows") or {}
            fii_dii_flows = fl
            sector_rotation = pkt.get("sector_rotation") or {}
            macro_radar = pkt.get("macro_radar") or []
            market_weather.update(
                {
                    "nsei_close": nsei_r.get("last_close"),
                    "nsei_bullish_sma200": nsei_r.get("bullish_sma200"),
                    "pct_above_sma50": ub.get("pct_above_sma50"),
                    "pct_above_sma200": ub.get("pct_above_sma200"),
                    "universe_name": ub.get("universe_name") or "watchlist",
                    "flow_regime_5d": fl.get("regime_5d") or "NO_FLOW_DATA",
                    "flow_regime_20d": fl.get("regime_20d") or "NO_FLOW_DATA",
                }
            )
            for sym, entry in (pkt.get("symbols") or {}).items():
                sc = (entry or {}).get("scorecard") or {}
                tech = (entry or {}).get("technicals") or {}
                xbrl = sc.get("xbrl") or {}
                val = sc.get("valuation") or {}
                sm = sc.get("smart_money") or (sc.get("pillars") or {}).get("smart_money") or {}
                dlv = sc.get("delivery") or {}
                cc_n = concall_counts.get(sym.upper(), 0)
                stock_scorecards.append(
                    {
                        "symbol": sym,
                        "revenue_cr": xbrl.get("revenue_cr"),
                        "pat_cr": xbrl.get("pat_cr"),
                        "revenue_yoy_pct": xbrl.get("revenue_yoy_pct"),
                        "pat_yoy_pct": xbrl.get("pat_yoy_pct"),
                        "pe_ratio": val.get("pe_ratio"),
                        "distance_from_52w_high_pct": val.get("distance_from_52w_high_pct"),
                        "momentum_rank": tech.get("momentum_rank"),
                        "next_earnings_date": val.get("next_earnings_date"),
                        "earnings_within_15_trading_days": bool(
                            val.get("earnings_within_15_trading_days")
                        ),
                        "smart_money_grade": sm.get("grade") or "NO_DATA",
                        "delivery_pct": dlv.get("delivery_pct"),
                        "delivery_signal": dlv.get("delivery_signal") or "NO_DELIVERY_DATA",
                        "concall_badge": f"{cc_n} PDF" if cc_n > 0 else "NO_DATA",
                        "overall_grade": sc.get("overall_grade") or "NO_DATA",
                    }
                )
        except Exception:
            stock_scorecards = []

    portfolio_risk: dict[str, Any] = {
        "open_count": len(open_positions),
        "portfolio_beta": "0.00" if not open_positions else "N/A",
        "max_pairwise_corr": "N/A",
    }
    if open_positions:
        try:
            from extensions.portfolio_risk import (
                compute_beta,
                compute_pairwise_correlation,
                load_daily_returns_from_csv,
            )

            b_ret = load_daily_returns_from_csv("^NSEI")
            r_map = {p["symbol"]: load_daily_returns_from_csv(p["symbol"]) for p in open_positions}
            w_beta = Decimal("0")
            b_ok = False
            for p in open_positions:
                notional = _d(p["entry_price"]) * Decimal(p["qty"])
                bt = compute_beta(r_map[p["symbol"]], b_ret)
                if bt is not None and current_equity > 0:
                    w_beta += (notional / current_equity) * bt
                    b_ok = True
            if b_ok:
                portfolio_risk["portfolio_beta"] = str(_q2(w_beta))
            syms_o = [p["symbol"] for p in open_positions]
            max_c: Decimal | None = None
            for i in range(len(syms_o)):
                for j in range(i + 1, len(syms_o)):
                    c_val = compute_pairwise_correlation(r_map[syms_o[i]], r_map[syms_o[j]])
                    if c_val is not None and (max_c is None or c_val > max_c):
                        max_c = c_val
            if max_c is not None:
                portfolio_risk["max_pairwise_corr"] = str(max_c)
        except Exception:
            pass

    return {
        "generated_at": now_utc.isoformat(),
        "kpis": {
            "starting_capital": str(_q2(starting_capital)),
            "current_equity": str(current_equity),
            "cash_balance": str(_q2(cash_balance)),
            "total_net_pnl": str(_q2(total_net_pnl)),
            "total_net_pnl_pct": str(pnl_pct),
            "max_drawdown_pct": str(max_dd_pct),
            "win_rate_pct": str(win_rate),
            "profit_factor": profit_factor,
            "kill_switch_active": ks_active,
            "kill_switch_reason": ks_reason,
            "kill_switch_at": ks_at,
            "vix_regime": regime.regime,
            "vix_value": str(regime.vix_value) if regime.vix_value is not None else "N/A",
            "vix_source": regime.source,
        },
        "sector_exposure": sector_exposure,
        "open_positions": open_positions,
        "closed_positions": closed_positions,
        "proposals": proposals,
        "risk_events": risk_events,
        "xbrl_health": xbrl_health,
        "catalyst_health": catalyst_health,
        "heartbeats": heartbeats,
        "reflections": reflections,
        "wfa": wfa_data,
        "attribution": attr_data,
        "drift": drift_data,
        "scorecards": stock_scorecards,
        "market_weather": market_weather,
        "fii_dii_flows": fii_dii_flows,
        "sector_rotation": sector_rotation,
        "macro_radar": macro_radar,
        "portfolio_risk": portfolio_risk,
        "graduation": {"met": grad_met, "total": grad_total},
    }


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>SkopaqTrader — Paper Soak Dashboard</title>
  <style>
    :root {
      --bg: #0f172a; --card: #1e293b; --border: #334155;
      --text: #f1f5f9; --muted: #94a3b8;
      --green: #22c55e; --red: #ef4444; --amber: #f59e0b; --blue: #38bdf8;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: system-ui, -apple-system, sans-serif;
      background: var(--bg); color: var(--text); padding: 20px;
    }
    header {
      display: flex; justify-content: space-between;
      align-items: center; margin-bottom: 16px;
    }
    h1 { margin: 0; font-size: 1.35rem; }
    .sub { color: var(--muted); font-size: 0.85rem; }
    .kpis {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 12px; margin-bottom: 20px;
    }
    .kpi {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; padding: 14px;
    }
    .kpi-label { color: var(--muted); font-size: 0.78rem; margin-bottom: 4px; }
    .kpi-val { font-size: 1.2rem; font-weight: 700; }
    .badge-ok { color: var(--green); }
    .badge-halt { color: var(--red); }
    .tabs { display: flex; gap: 8px; margin-bottom: 14px; }
    .tab-btn {
      background: var(--card); color: var(--muted); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 14px; cursor: pointer; font-weight: 600;
    }
    .tab-btn.active { color: var(--text); border-color: var(--blue); }
    .panel {
      display: none; background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; padding: 16px; margin-bottom: 16px;
    }
    .panel.active { display: block; }
    h2 { margin: 0 0 10px; font-size: 1rem; color: var(--blue); }
    h3 { margin: 18px 0 8px; font-size: 0.92rem; color: var(--muted); }
    table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
    th, td {
      text-align: left; padding: 8px 10px;
      border-bottom: 1px solid var(--border); vertical-align: top;
    }
    th { color: var(--muted); font-weight: 600; }
    input[type=search] {
      background: var(--bg); color: var(--text); border: 1px solid var(--border);
      border-radius: 6px; padding: 7px 10px; width: 280px; margin-bottom: 12px;
    }
    button.refresh {
      background: var(--blue); color: #0f172a; border: none; border-radius: 6px;
      padding: 7px 12px; font-weight: 700; cursor: pointer;
    }
    .muted { color: var(--muted); font-size: 0.82rem; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>SkopaqTrader — Paper Soak Observability</h1>
      <div class="sub">Read-only PostgreSQL view · <span id="updated">Loading…</span></div>
      <div id="grad-bar" class="sub" style="margin-top:6px;"></div>
    </div>
    <button class="refresh" onclick="loadData()">Refresh</button>
  </header>

  <section class="kpis" id="kpi-bar"></section>

  <div class="tabs">
    <button class="tab-btn active" onclick="showTab('tab1', this)">
      Positions &amp; Risk Audit
    </button>
    <button class="tab-btn" onclick="showTab('tab2', this)">Data Lake Health</button>
    <button class="tab-btn" onclick="showTab('tab3', this)">Reflection Memory</button>
    <button class="tab-btn" onclick="showTab('tab4', this)">Walk-Forward Backtest</button>
    <button class="tab-btn" onclick="showTab('tab5', this)">Weekly Attribution</button>
  </div>

  <section id="tab1" class="panel active">
    <div id="market-weather" class="kpi" style="margin-bottom:12px;"></div>
    <div id="macro-sector-strip" class="kpi" style="margin-bottom:12px;"></div>
    <div id="risk-summary" class="kpi" style="margin-bottom:12px;"></div>
    <div class="kpi" style="margin-bottom:12px;">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <strong>Research Any NSE Company:</strong>
        <input id="res-sym" type="text" placeholder="e.g. TCS, BEL, TRENT"
          style="background:#0f172a;color:#f1f5f9;border:1px solid #334155;
                 border-radius:6px;padding:5px 8px;width:190px;" />
        <button class="refresh" onclick="runCompanyResearch()">Research</button>
      </div>
      <div id="res-output" class="muted" style="margin-top:8px;"></div>
    </div>
    <h2>Open Positions</h2>
    <div id="open-pos"></div>
    <h3>Per-Sector Open Exposure (Cap: 2 positions / 35% equity)</h3>
    <div id="sector-exp"></div>
    <h3>Pending &amp; Recent Proposals (HITL Queue — read-only)</h3>
    <div id="prop-list"></div>
    <h3>Stock Insights Scorecard (Latest Context Packet)</h3>
    <div id="stock-scorecards"></div>
    <p class="muted" style="margin-top:6px;">
      Note: Valuation metrics (P/E, P/B, 52W High, Next Earnings) come from yfinance
      (indicative, 12h cached); quarterly Revenue, PAT &amp; Margins come strictly
      from NSE XBRL filings.
    </p>
    <h3>Closed Trade History (Net of NSE Charges)</h3>
    <div id="closed-pos"></div>
    <h3>Recent Risk Events &amp; Rejections</h3>
    <div id="risk-ev"></div>
  </section>

  <section id="tab2" class="panel">
    <h2>Job Heartbeats</h2>
    <div id="hb-strip"></div>
    <h3>XBRL Financials Coverage</h3>
    <div id="xbrl-health"></div>
    <h3>Catalyst Freshness (Age in Hours)</h3>
    <div id="cat-health"></div>
  </section>

  <section id="tab3" class="panel">
    <h2>Trade Reflection Memory</h2>
    <input
      id="ref-search"
      type="search"
      placeholder="Search symbol, outcome, rule, regime…"
      oninput="renderReflections()"
    />
    <div id="ref-table"></div>
  </section>

  <section id="tab4" class="panel">
    <h2>Rolling Walk-Forward Backtest</h2>
    <div id="wfa-summary" class="muted">No wfa_latest.json artifact found yet.</div>
    <h3>Stitched OOS Equity Curve</h3>
    <div id="wfa-chart"></div>
    <h3>Per-Window IS vs. OOS</h3>
    <div id="wfa-windows"></div>
  </section>

  <section id="tab5" class="panel">
    <h2>Weekly Attribution &amp; Calibration</h2>
    <div id="attr-summary" class="muted">No weekly_attribution_latest.json found yet.</div>
    <h3>Conviction Calibration</h3>
    <div id="attr-conv"></div>
    <h3>VIX Regime Breakdown</h3>
    <div id="attr-regime"></div>
    <h3>Sector Breakdown</h3>
    <div id="attr-sector"></div>
    <h3>HITL Counterfactual Audit</h3>
    <div id="attr-cf"></div>
  </section>

  <script>
    let snapshot = null;

    function showTab(id, btn) {
      document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.getElementById(id).classList.add('active');
      btn.classList.add('active');
    }

    function esc(v) {
      return String(v ?? '').replace(/[&<>"']/g, c => (
        {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]
      ));
    }

    function tableHtml(headers, rows) {
      if (!rows.length) return '<div class="muted">No rows recorded yet.</div>';
      const th = headers.map(h => `<th>${esc(h)}</th>`).join('');
      const tr = rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('');
      return `<table><thead><tr>${th}</tr></thead><tbody>${tr}</tbody></table>`;
    }

    function renderReflections() {
      if (!snapshot) return;
      const q = (document.getElementById('ref-search').value || '').toLowerCase();
      const filtered = snapshot.reflections.filter(r =>
        JSON.stringify(r).toLowerCase().includes(q)
      );
      document.getElementById('ref-table').innerHTML = tableHtml(
        [
          'Pos', 'Symbol', 'Outcome', 'Net PnL', 'Days',
          'Original Thesis', 'What Worked', 'What Failed', 'Lesson Rule', 'Regime'
        ],
        filtered.map(r => [
          r.position_id, esc(r.symbol), esc(r.outcome), esc(r.net_pnl), r.holding_days,
          esc(JSON.stringify(r.thesis_snapshot)), esc(r.what_worked), esc(r.what_failed),
          esc(r.lesson_rule), esc(r.regime_tag)
        ])
      );
    }

    async function loadData() {
      const resp = await fetch('/api/snapshot');
      snapshot = await resp.json();
      document.getElementById('updated').textContent = 'Updated: ' + snapshot.generated_at;
      const g = snapshot.graduation || {met: 0, total: 7};
      const pct = Math.round((g.met / (g.total || 7)) * 100);
      const modeLbl = g.met === g.total ? 'ELIGIBLE FOR REVIEW' : 'PAPER ONLY';
      document.getElementById('grad-bar').innerHTML = (
        `<strong>Graduation Readiness: ${g.met} / ${g.total} Criteria Met — ${modeLbl}</strong>` +
        `<div style="width:260px;height:6px;background:#334155;border-radius:4px;margin-top:4px">` +
        `<div style="width:${pct}%;height:6px;background:#38bdf8;border-radius:4px"></div></div>`
      );

      const k = snapshot.kpis;
      const ksClass = k.kill_switch_active ? 'badge-halt' : 'badge-ok';
      const ksText = k.kill_switch_active ? 'HALTED' : 'CLEAR';
      const cards = [
        ['Starting Capital', '₹' + k.starting_capital, ''],
        ['Current Equity', '₹' + k.current_equity, ''],
        [
          'Total Net PnL',
          `₹${k.total_net_pnl} (${k.total_net_pnl_pct}%)`,
          Number(k.total_net_pnl) >= 0 ? 'badge-ok' : 'badge-halt'
        ],
        [
          'Max Drawdown',
          k.max_drawdown_pct + '%',
          Number(k.max_drawdown_pct) >= 2 ? 'badge-halt' : ''
        ],
        ['Win Rate', k.win_rate_pct + '%', ''],
        ['Profit Factor', k.profit_factor, ''],
        ['Kill Switch', ksText, ksClass],
        [
          'India VIX Regime',
          `${k.vix_regime} (${k.vix_value})`,
          k.vix_regime === 'STRESS' ? 'badge-halt' : (k.vix_regime === 'CALM' ? 'badge-ok' : '')
        ],
      ];
      document.getElementById('kpi-bar').innerHTML = cards.map(
        ([label, val, cls]) => (
          `<div class="kpi"><div class="kpi-label">${esc(label)}</div>` +
          `<div class="kpi-val ${cls}">${esc(val)}</div></div>`
        )
      ).join('');

      document.getElementById('open-pos').innerHTML = tableHtml(
        [
          'ID', 'Symbol', 'Sector', 'Side', 'Qty', 'Entry',
          'Stop (Dist %)', 'Target (Dist %)', 'Entry Fees', 'Opened'
        ],
        snapshot.open_positions.map(p => [
          p.id, esc(p.symbol), esc(p.sector), esc(p.side), p.qty, esc(p.entry_price),
          `${esc(p.stop_loss)} (${esc(p.dist_to_stop_pct)}%)`,
          `${esc(p.target_price)} (${esc(p.dist_to_target_pct)}%)`,
          esc(p.entry_fees), esc(p.opened_at)
        ])
      );
      document.getElementById('sector-exp').innerHTML = tableHtml(
        ['Sector', 'Open Positions', 'Notional (INR)', '% of Equity'],
        snapshot.sector_exposure.map(s => [
          esc(s.sector), s.open_count, esc(s.notional), esc(s.pct_of_equity) + '%'
        ])
      );
      document.getElementById('prop-list').innerHTML = tableHtml(
        [
          'ID', 'Symbol', 'Sector', 'Side', 'Entry', 'SL', 'TGT',
          'Qty', 'Risk INR', 'VIX', 'Status', 'Expires'
        ],
        (snapshot.proposals || []).map(p => [
          p.id, esc(p.symbol), esc(p.sector), esc(p.side),
          esc(p.proposed_entry), esc(p.stop_loss), esc(p.target_price),
          p.qty, esc(p.risk_inr), esc(p.vix_regime), esc(p.status), esc(p.expires_at)
        ])
      );
      const mw = snapshot.market_weather || {};
      const pr = snapshot.portfolio_risk || {};
      const nseiTrend = mw.nsei_bullish_sma200 === true
        ? 'BULL (>200-SMA)'
        : (mw.nsei_bullish_sma200 === false ? 'DEFENSIVE (<=200-SMA)' : 'N/A');
      document.getElementById('market-weather').innerHTML = (
        `<strong>Market Weather:</strong> ^NSEI ${esc(mw.nsei_close ?? 'N/A')} ` +
        `[${esc(nseiTrend)}] · VIX ${esc(mw.vix_regime ?? 'N/A')} ` +
        `(${esc(mw.vix_value ?? 'N/A')}) ` +
        `· Breadth(${esc(mw.universe_name ?? 'N/A')}): ` +
        `${esc(mw.pct_above_sma50 ?? 'N/A')}% &gt;50-SMA / ` +
        `${esc(mw.pct_above_sma200 ?? 'N/A')}% &gt;200-SMA · ` +
        `Flows 5d=${esc(mw.flow_regime_5d ?? 'NO_FLOW_DATA')} / ` +
        `20d=${esc(mw.flow_regime_20d ?? 'NO_FLOW_DATA')}`
      );
      const sr = snapshot.sector_rotation || {};
      const leads = (sr.top_leaders || []).map(
        s => `${esc(s.sector)} (${esc(s.quadrant)} 1M:${esc(s.rs_1m_pct)}%)`
      ).join(', ') || 'N/A';
      const lags = (sr.bottom_laggards || []).map(
        s => `${esc(s.sector)} (3M:${esc(s.rs_3m_pct)}%)`
      ).join(', ') || 'N/A';
      const mac = (snapshot.macro_radar || []).map(
        m => `${esc(m.driver)}=${esc(m.last_close)} (${esc(m.chg_21d_pct)}% [${esc(m.impact_tag)}])`
      ).join(' · ') || 'N/A';
      document.getElementById('macro-sector-strip').innerHTML = (
        `<strong>Sector Rotation:</strong> Leaders: ${leads} | Laggards: ${lags}` +
        `<br/><strong>India Macro (21d):</strong> ${mac}`
      );
      document.getElementById('risk-summary').innerHTML = (
        `<strong>Risk Cage Readout:</strong> Open=${esc(pr.open_count ?? 0)} ` +
        `· Portfolio Beta=${esc(pr.portfolio_beta ?? '0.00')} (Cap: 1.35 CALM / 1.00 ELEV) ` +
        `· Max Pairwise Corr=${esc(pr.max_pairwise_corr ?? 'N/A')} (Cap: 0.75)`
      );
      document.getElementById('stock-scorecards').innerHTML = tableHtml(
        [
          'Symbol', 'Revenue (Cr)', 'PAT (Cr)', 'Rev YoY %', 'P/E',
          '52W High %', 'Mom Rank', 'Delivery %', 'Earnings Warning',
          'Smart Money', 'Concall', 'Health'
        ],
        (snapshot.scorecards || []).map(s => [
          esc(s.symbol),
          s.revenue_cr ?? 'NO_XBRL',
          s.pat_cr ?? 'NO_XBRL',
          s.revenue_yoy_pct ?? 'N/A',
          s.pe_ratio ?? 'N/A',
          s.distance_from_52w_high_pct ?? 'N/A',
          s.momentum_rank ?? 'N/A',
          s.delivery_pct ? `${esc(s.delivery_pct)}% (${esc(s.delivery_signal)})` : 'N/A',
          s.earnings_within_15_trading_days
            ? 'WARN (' + esc(s.next_earnings_date ?? '') + ')'
            : (s.next_earnings_date ? esc(s.next_earnings_date) : 'OK/NA'),
          esc(s.smart_money_grade ?? 'NO_DATA'),
          esc(s.concall_badge ?? 'NO_DATA'),
          esc(s.overall_grade ?? 'NO_DATA')
        ])
      );
      document.getElementById('closed-pos').innerHTML = tableHtml(
        [
          'ID', 'Symbol', 'Side', 'Qty', 'Entry',
          'Exit', 'Reason', 'Total Fees', 'Net PnL', 'Closed'
        ],
        snapshot.closed_positions.map(p => [
          p.id, esc(p.symbol), esc(p.side), p.qty, esc(p.entry_price), esc(p.exit_price),
          esc(p.exit_reason), esc(p.total_fees), esc(p.net_pnl), esc(p.closed_at)
        ])
      );
      document.getElementById('risk-ev').innerHTML = tableHtml(
        ['ID', 'Symbol', 'Action', 'Decision', 'Reason', 'Timestamp'],
        snapshot.risk_events.map(e => [
          e.id, esc(e.symbol), esc(e.action), esc(e.decision), esc(e.reason), esc(e.created_at)
        ])
      );
      document.getElementById('hb-strip').innerHTML = tableHtml(
        ['Job', 'Status', 'Last Started (UTC)', 'Last Succeeded (UTC)', 'Duration (ms)'],
        (snapshot.heartbeats || []).map(h => [
          esc(h.job_name), esc(h.last_status), esc(h.last_started_at),
          esc(h.last_succeeded_at), h.duration_ms ?? 'N/A'
        ])
      );
      document.getElementById('xbrl-health').innerHTML = tableHtml(
        ['Symbol', 'Quarter Count', 'Latest Period End'],
        snapshot.xbrl_health.map(x => [esc(x.symbol), x.quarter_count, esc(x.latest_period_end)])
      );
      document.getElementById('cat-health').innerHTML = tableHtml(
        ['Symbol', 'Rows', 'Latest Fetched (UTC)', 'Age (Hours)'],
        snapshot.catalyst_health.map(c => [
          esc(c.symbol), c.count, esc(c.latest_fetched_at), esc(c.age_hours)
        ])
      );
      renderReflections();
      renderWfa();
      renderAttribution();
    }

    function renderAttribution() {
      const a = snapshot && snapshot.attribution;
      if (!a || !a.core_stats) return;
      const cs = a.core_stats;
      const ds = (snapshot && snapshot.drift && snapshot.drift.overall_status) || 'N/A';
      const dsCls = (ds === 'DRIFT_CRITICAL' || ds === 'DECAY_ALERT')
        ? 'badge-halt' : (ds === 'OK' ? 'badge-ok' : '');
      document.getElementById('attr-summary').innerHTML = (
        `<strong>Drift: <span class="${dsCls}">${esc(ds)}</span></strong>` +
        ` · <strong>Expectancy: ₹${esc(cs.expectancy_inr)}</strong>` +
        ` · Profit Factor: ${esc(cs.profit_factor)}` +
        ` · Win Rate: ${esc(cs.win_rate_pct)}%` +
        ` · Sharpe: ${esc(cs.sharpe_annualized)}` +
        ` · Sortino: ${esc(cs.sortino_annualized)}` +
        ` · Bootstrap p: ${esc(cs.bootstrap_pvalue ?? 'N/A')}` +
        ` · Fee Drag: ₹${esc(cs.total_fee_drag_inr)} (${esc(cs.fee_drag_pct_of_gross_profit)}%)`
      );
      const bucketRows = arr => (arr || []).map(b => [
        esc(b.bucket), b.count, esc(b.win_rate_pct) + '%', esc(b.net_pnl), esc(b.avg_net_pnl)
      ]);
      const bh = ['Bucket', 'Trades', 'Win Rate', 'Net PnL', 'Avg Net PnL'];
      document.getElementById('attr-conv').innerHTML = tableHtml(
        bh, bucketRows(a.conviction_calibration)
      );
      document.getElementById('attr-regime').innerHTML = tableHtml(
        bh, bucketRows(a.regime_breakdown)
      );
      document.getElementById('attr-sector').innerHTML = tableHtml(
        bh, bucketRows(a.sector_breakdown)
      );
      const cf = a.hitl_counterfactual || {};
      document.getElementById('attr-cf').innerHTML = (
        `<div class="muted">Evaluated: ${cf.evaluated_count || 0} · ` +
        `Avoided Losses: ${cf.avoided_losses || 0} · ` +
        `Skipped Winners: ${cf.skipped_winners || 0}</div>` +
        tableHtml(
          ['ID', 'Symbol', 'Side', 'Status', 'Days', 'Entry', 'Close', 'Hypo PnL', 'Verdict'],
          (cf.items || []).map(x => [
            x.proposal_id, esc(x.symbol), esc(x.side), esc(x.status),
            x.trading_days_elapsed, esc(x.proposed_entry), esc(x.current_close),
            esc(x.hypothetical_pnl), esc(x.verdict)
          ])
        )
      );
    }

    function renderWfa() {
      const wfa = snapshot && snapshot.wfa;
      if (!wfa || !wfa.stitched_oos) return;
      const s = wfa.stitched_oos;
      const cls = s.wfe_status === 'PASS' ? 'badge-ok' : 'badge-halt';
      document.getElementById('wfa-summary').innerHTML = (
        `<strong>Strategy: ${esc(wfa.strategy ?? 'unknown')}</strong>` +
        ` · Universe: ${esc(wfa.universe ?? 'N/A')}` +
        ` · Data End: ${esc(wfa.data_end_date ?? 'N/A')}` +
        ` · <strong>WFE: <span class="${cls}">` +
        `${esc(s.wfe)} (${esc(s.wfe_status)})</span></strong>` +
        ` · Equity-Only: ${esc(s.equity_only_net_return_pct ?? s.total_net_return_pct)}%` +
        ` · Cash-Swept: ${esc(s.cash_swept_net_return_pct ?? s.total_net_return_pct)}%` +
        ` · Util: ${esc(s.avg_capital_utilization_pct ?? 'N/A')}%` +
        ` · NIFTY 50: ${esc(s.benchmark_return_pct ?? 'N/A')}%` +
        ` · Alpha(Swept): ${esc(s.excess_return_cash_swept_pct ?? s.excess_return_pct ?? 'N/A')}%` +
        ` · IR: ${esc(s.information_ratio ?? 'N/A')}` +
        ` · Bootstrap p: ${esc(s.bootstrap_pvalue ?? 'N/A')}` +
        ` · OOS Ann: ${esc(s.oos_annualized_return_pct)}%` +
        ` · IS Avg Ann: ${esc(s.is_avg_annualized_return_pct)}%` +
        ` · Max DD: ${esc(s.max_drawdown_pct)}%` +
        ` · Trades: ${esc(s.total_trades)}` +
        ` · Fee Drag: ₹${esc(s.total_fee_drag_inr)}`
      );
      const curve = wfa.equity_curve || [];
      if (curve.length > 1) {
        const vals = curve.map(p => Number(p.equity));
        const minV = Math.min(...vals), maxV = Math.max(...vals);
        const span = (maxV - minV) || 1;
        const pts = vals.map((v, i) => {
          const x = (i / (vals.length - 1)) * 760;
          const y = 130 - ((v - minV) / span) * 110;
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        }).join(' ');
        document.getElementById('wfa-chart').innerHTML = (
          '<svg viewBox="0 0 760 140" style="width:100%;max-width:760px;height:140px;' +
          'background:#0f172a;border-radius:8px;border:1px solid #334155">' +
          `<polyline fill="none" stroke="#38bdf8" stroke-width="2" points="${pts}" /></svg>`
        );
      }
      document.getElementById('wfa-windows').innerHTML = tableHtml(
        ['#', 'IS Range', 'OOS Range', 'EMA/ATR', 'IS Ann %', 'OOS Ann %', 'WFE', 'Fee Drag'],
        (wfa.windows || []).map(w => [
          w.window, esc(w.is_range), esc(w.oos_range),
          `${w.selected_params.ema_fast}/${w.selected_params.ema_slow}/` +
          `${w.selected_params.atr_stop_mult}`,
          esc(w.is_metrics.annualized_return_pct) + '%',
          esc(w.oos_metrics.annualized_return_pct) + '%',
          esc(w.wfe), esc(w.oos_metrics.total_fee_drag_inr)
        ])
      );
    }

    async function runCompanyResearch() {
      const raw = (document.getElementById('res-sym').value || '').trim().toUpperCase();
      const out = document.getElementById('res-output');
      if (!raw) { out.textContent = 'Enter an NSE symbol.'; return; }
      out.textContent = `Researching ${raw}…`;
      try {
        const resp = await fetch(`/api/research/${encodeURIComponent(raw)}`);
        const data = await resp.json();
        if (!resp.ok) {
          out.textContent = `Error: ${data.detail || resp.statusText}`;
          return;
        }
        const f = data.forensics || {};
        const t = data.technicals || {};
        const sc = (data.scorecard || {}).valuation || {};
        const dlv = data.delivery || {};
        const sq = data.sector_quadrant || {};
        const pc = data.peer_comparison || {};
        const bullets = (data.takeaways || []).map(b => `<li>${esc(b)}</li>`).join('');
        const peerRows = (pc.peers || []).map(p => [
          p.peer_rank, esc(p.symbol), p.pe_ratio ?? 'N/A',
          p.pe_vs_median_pct != null ? `${esc(p.pe_vs_median_pct)}%` : 'N/A',
          p.roe_pct ?? 'N/A', p.rs_63d_pct ?? 'N/A',
          p.delivery_pct != null ? `${esc(p.delivery_pct)}%` : 'N/A',
          p.composite_score ?? 'N/A'
        ]);
        const peerTbl = peerRows.length
          ? `<div style="margin-top:8px;"><strong>Peer Benchmark ` +
            `(${esc(pc.peer_rank_label || '')} in ${esc(pc.peer_group || '')}, ` +
            `Median P/E: ${esc(pc.peer_median_pe ?? 'N/A')}):</strong> ` +
            `${esc(pc.relative_edge_summary || '')}` +
            tableHtml(
              ['Rank', 'Symbol', 'P/E', 'vs Med%', 'ROE%', '3M RS%', 'Deliv%', 'Score'],
              peerRows
            ) +
            `</div>`
          : '';
        out.innerHTML = (
          `<strong>${esc(data.symbol)} (${esc(data.sector)})</strong> — ` +
          `Verdict: <strong>${esc(data.verdict)}</strong> · ` +
          `OCF/PAT: ${esc((f.cashflow_quality || {}).status)} · ` +
          `Growth: ${esc((f.growth_trajectory || {}).label)} · ` +
          `Margins: ${esc((f.margin_discipline || {}).label)} · ` +
          `Delivery: ${esc(dlv.delivery_pct ?? 'N/A')}% (${esc(dlv.delivery_signal ?? 'N/A')}) · ` +
          `Sector: ${esc(sq.index ?? 'N/A')} [${esc(sq.quadrant ?? 'UNKNOWN')}] · ` +
          `P/E: ${esc(sc.pe_ratio ?? 'N/A')} · ` +
          `RS 3M: ${esc(t.rs_63d_pct ?? 'N/A')}% · ` +
          `Concalls: ${esc((data.concalls || {}).doc_count ?? 0)} PDF(s) · ` +
          `Sources: ${esc((data.provenance || []).join(', ') || 'NONE')}` +
          `<ul style="margin:6px 0 0 18px;">${bullets}</ul>` +
          peerTbl
        );
      } catch (err) {
        out.textContent = `Request failed: ${err}`;
      }
    }

    loadData();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML)


@app.get("/api/snapshot")
def api_snapshot() -> dict[str, Any]:
    return fetch_dashboard_snapshot()


@app.get("/api/research/{symbol}")
def api_research(symbol: str) -> dict[str, Any]:
    from fastapi import HTTPException

    from extensions.research_company import REPORTS_DIR, research_company, validate_symbol

    try:
        sym = validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Fast local JSON cache check before invoking research_company()
    cached_files = sorted(REPORTS_DIR.glob(f"company_research_{sym}_*.json"))
    if cached_files:
        try:
            return json.loads(cached_files[-1].read_text(encoding="utf-8"))
        except Exception:
            pass
    return research_company(sym, db_dsn=_db_dsn())
