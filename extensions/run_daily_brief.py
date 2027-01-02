"""Daily read-only/paper research brief runner.

Combines:
  Step A: Optional catalyst_worker.py discovery/fetch cycle (--skip-crawl to skip)
  Step B: Verified financials + fresh catalysts from data_mcp_server helpers
  Step C: SkopaqTradingGraph.analyze() in strict read-only/paper mode
  Step D: Timestamped Markdown report at reports/brief_YYYY-MM-DD.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# Ensure repo root is importable when invoked as `python extensions/run_daily_brief.py`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.approval_cli import enqueue_proposal  # noqa: E402
from extensions.auto_fundamentals import sync_company_financials  # noqa: E402
from extensions.backtest_wfa import (  # noqa: E402
    Bar,
    _needs_csv_refresh,
    compute_momentum_score,
    is_nsei_regime_bullish,
    most_recent_completed_nse_day,
    sanitize_ohlcv_df,
)
from extensions.bse_filings_fetcher import fetch_bse_company_pdfs  # noqa: E402
from extensions.catalyst_worker import (  # noqa: E402
    DEFAULT_DB_DSN,
    RunStats,
    discover_candidates,
    fetch_candidates,
    persist_rows,
)
from extensions.data_mcp_server import (  # noqa: E402
    get_fresh_catalysts,
    get_past_lessons,
    get_verified_financials,
)
from extensions.flow_tracker import (  # noqa: E402
    fetch_and_store_daily_flows,
    get_flow_regime_summary,
)
from extensions.fundamental_insights import build_stock_scorecard  # noqa: E402
from extensions.notifier import _deliver  # noqa: E402
from extensions.paper_ledger import PaperLedger  # noqa: E402
from extensions.regime_guard import get_current_regime  # noqa: E402
from extensions.universe import NIFTY50_SECTOR_MAP, UNIVERSES, WATCHLIST5_SYMBOLS  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
CRORE = Decimal("10000000")
SHORTLIST_TOP_N = 8
MIN_SCAN_ADV_CRORE = Decimal("25")
MAX_SCAN_ANN_VOL = Decimal("0.55")

REPORTS_DIR = REPO_ROOT / "reports"
LLM_KEY_VARS = (
    "OPENAI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
    "OPENROUTER_API_KEY",
    "SKOPAQ_GOOGLE_API_KEY",
    "SKOPAQ_ANTHROPIC_API_KEY",
    "SKOPAQ_XAI_API_KEY",
    "SKOPAQ_PERPLEXITY_API_KEY",
    "SKOPAQ_OPENROUTER_API_KEY",
)


class ReadOnlyNullExecutor:
    """Guardrail executor that raises if any order-execution method is invoked."""

    async def execute_signal(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            "Order execution is strictly forbidden in run_daily_brief.py (read-only/paper mode)."
        )

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(
            f"Forbidden executor attribute access '{name}' in read-only/paper mode."
        )


def has_llm_api_key() -> bool:
    return any(os.environ.get(var, "").strip() for var in LLM_KEY_VARS)


def _most_recent_completed_nse_day(ref_dt: Optional[datetime] = None) -> date:
    """Return the most recent completed NSE trading day relative to IST (16:00 cutoff)."""
    return most_recent_completed_nse_day(ref_dt)


def _ensure_fresh_csv(
    ticker: str,
    cache_name: str,
    *,
    years: int = 3,
    hist_dir: Optional[Path] = None,
) -> tuple[Optional[Path], bool]:
    """Return (csv_path, data_stale). Refreshes via yfinance strictly through completed EOD."""
    target_dir = hist_dir or (REPO_ROOT / "data" / "historical")
    target_dir.mkdir(parents=True, exist_ok=True)
    candidates = sorted(target_dir.glob(f"{cache_name}_*.csv"))
    csv_path = candidates[-1] if candidates else (target_dir / f"{cache_name}_{years}y.csv")
    last_completed_day = _most_recent_completed_nse_day()

    import pandas as pd

    df_existing: Optional[pd.DataFrame] = None
    if csv_path.exists():
        try:
            df_existing = pd.read_csv(csv_path, index_col=0, parse_dates=True)
        except Exception:
            df_existing = None

    if not _needs_csv_refresh(df_existing, csv_path, ticker, last_completed_day):
        return csv_path, False

    try:
        import yfinance as yf

        start = last_completed_day - timedelta(days=int(years * 365 + 30))
        end_excl = last_completed_day + timedelta(days=1)
        df_new = yf.Ticker(ticker).history(
            start=start.isoformat(),
            end=end_excl.isoformat(),
            interval="1d",
            auto_adjust=False,
        )
        cleaned = sanitize_ohlcv_df(df_new, last_completed_day)
        if not cleaned.empty:
            cleaned.to_csv(csv_path)
            idx_new = cleaned.index[-1]
            new_dt = idx_new.date() if hasattr(idx_new, "date") else pd.to_datetime(idx_new).date()
            return csv_path, (new_dt < last_completed_day)
    except Exception:
        pass

    if csv_path.exists():
        return csv_path, True
    return None, True


def _compute_symbol_technicals(symbol: str, *, refresh_csv: bool = True) -> dict[str, Any]:
    """Compute EMA(20), ATR(14), 20d high/low, ADV(20d) & momentum strictly in Decimal."""
    sym_u = symbol.upper()
    if refresh_csv:
        csv_path, data_stale = _ensure_fresh_csv(f"{sym_u}.NS", sym_u, years=3)
    else:
        hist_dir = REPO_ROOT / "data" / "historical"
        candidates = sorted(hist_dir.glob(f"{sym_u}_*.csv")) if hist_dir.exists() else []
        csv_path = candidates[-1] if candidates else None
        data_stale = False
    if csv_path is None or not csv_path.exists():
        return {"available": False, "note": "No cached historical CSV found.", "data_stale": True}
    import pandas as pd

    df = pd.read_csv(csv_path, index_col=0, parse_dates=True)
    if df is None or len(df) < 21:
        return {"available": False, "note": "Insufficient cached history.", "data_stale": True}
    q2 = Decimal("0.01")
    last_idx = df.index[-1]
    data_as_of_date = (
        last_idx.date() if hasattr(last_idx, "date") else pd.to_datetime(last_idx).date()
    )
    closes_all = [Decimal(str(x)) for x in df["Close"].dropna()]
    closes = closes_all[-30:]
    highs = [Decimal(str(x)) for x in df["High"].tail(20)]
    lows = [Decimal(str(x)) for x in df["Low"].tail(20)]
    last_close = closes[-1]
    sma_50 = (
        (sum(closes_all[-50:], Decimal("0")) / Decimal("50")).quantize(q2, rounding=ROUND_HALF_UP)
        if len(closes_all) >= 50
        else None
    )
    sma_100 = (
        (sum(closes_all[-100:], Decimal("0")) / Decimal("100")).quantize(q2, rounding=ROUND_HALF_UP)
        if len(closes_all) >= 100
        else None
    )
    sma_200 = (
        (sum(closes_all[-200:], Decimal("0")) / Decimal("200")).quantize(q2, rounding=ROUND_HALF_UP)
        if len(closes_all) >= 200
        else None
    )
    ann_vol_20d: Optional[Decimal] = None
    if len(closes_all) >= 21:
        rets = [
            (closes_all[i] - closes_all[i - 1]) / closes_all[i - 1]
            for i in range(len(closes_all) - 20, len(closes_all))
            if closes_all[i - 1] > 0
        ]
        if len(rets) >= 2:
            n_r = Decimal(len(rets))
            mean_r = sum(rets, Decimal("0")) / n_r
            var_r = sum(((r - mean_r) ** 2 for r in rets), Decimal("0")) / (n_r - Decimal("1"))
            ann_vol_20d = (var_r.sqrt() * Decimal("252").sqrt()).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
    tail20 = df.tail(20)
    turnover_vals = [
        Decimal(str(row["Close"]))
        * Decimal(str(int(row["Volume"]) if pd.notna(row["Volume"]) else 0))
        for _, row in tail20.iterrows()
    ]
    adv_20d_inr = (sum(turnover_vals, Decimal("0")) / Decimal(len(turnover_vals))).quantize(
        q2, rounding=ROUND_HALF_UP
    )
    adv_20d_crore = (adv_20d_inr / CRORE).quantize(q2, rounding=ROUND_HALF_UP)
    alpha = Decimal("2") / Decimal("21")
    ema = closes[0]
    for c in closes[1:]:
        ema = (c * alpha) + (ema * (Decimal("1") - alpha))
    trs: list[Decimal] = []
    for i in range(len(df) - 14, len(df)):
        h = Decimal(str(df["High"].iloc[i]))
        lo = Decimal(str(df["Low"].iloc[i]))
        pc = Decimal(str(df["Close"].iloc[i - 1]))
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    atr = sum(trs, Decimal("0")) / Decimal(len(trs))
    hist_bars = [
        Bar(
            trade_date=idx.date() if hasattr(idx, "date") else datetime.now(timezone.utc).date(),
            open=Decimal(str(row["Open"])),
            high=Decimal(str(row["High"])),
            low=Decimal(str(row["Low"])),
            close=Decimal(str(row["Close"])),
            volume=int(row["Volume"]) if pd.notna(row["Volume"]) else 0,
        )
        for idx, row in df.tail(140).iterrows()
    ]
    mom_score = compute_momentum_score(hist_bars, lookback_days=63)
    return {
        "available": True,
        "last_close": str(last_close.quantize(q2, rounding=ROUND_HALF_UP)),
        "ema_20": str(ema.quantize(q2, rounding=ROUND_HALF_UP)),
        "sma_50": str(sma_50) if sma_50 is not None else None,
        "sma_100": str(sma_100) if sma_100 is not None else None,
        "sma_200": str(sma_200) if sma_200 is not None else None,
        "above_sma50": (last_close > sma_50) if sma_50 is not None else None,
        "above_sma100": (last_close > sma_100) if sma_100 is not None else None,
        "above_sma200": (last_close > sma_200) if sma_200 is not None else None,
        "ann_vol_20d": str(ann_vol_20d) if ann_vol_20d is not None else None,
        "atr_14": str(atr.quantize(q2, rounding=ROUND_HALF_UP)),
        "high_20d": str(max(highs).quantize(q2, rounding=ROUND_HALF_UP)),
        "low_20d": str(min(lows).quantize(q2, rounding=ROUND_HALF_UP)),
        "adv_20d_inr": str(adv_20d_inr),
        "adv_20d_crore": str(adv_20d_crore),
        "data_as_of_date": data_as_of_date.isoformat(),
        "data_stale": bool(data_stale),
        "momentum_score_63d": str(mom_score) if mom_score is not None else None,
        "source_csv": csv_path.name,
    }


def _compute_nsei_regime_status(*, refresh_csv: bool = True) -> dict[str, Any]:
    if refresh_csv:
        csv_path, data_stale = _ensure_fresh_csv("^NSEI", "NSEI", years=3)
    else:
        hist_dir = REPO_ROOT / "data" / "historical"
        candidates = sorted(hist_dir.glob("NSEI_*.csv")) if hist_dir.exists() else []
        csv_path = candidates[-1] if candidates else None
        data_stale = False
    if csv_path is None or not csv_path.exists():
        return {"available": False, "bullish_sma200": None, "data_stale": True}
    import pandas as pd

    df = pd.read_csv(csv_path, index_col=0, parse_dates=True)
    col = "Adj Close" if "Adj Close" in df.columns else "Close"
    closes = [Decimal(str(x)) for x in df[col].dropna().tail(220)]
    last_idx = df.index[-1]
    as_of = last_idx.date() if hasattr(last_idx, "date") else pd.to_datetime(last_idx).date()
    return {
        "available": True,
        "last_close": str(closes[-1].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "bullish_sma200": is_nsei_regime_bullish(closes, sma_period=200),
        "data_as_of_date": as_of.isoformat(),
        "data_stale": bool(data_stale),
    }


def compute_universe_breadth(
    tech_map: dict[str, dict[str, Any]],
    *,
    sector_map: Optional[dict[str, str]] = None,
    universe_name: str = "nifty50",
    shortlisted_count: int = 0,
    earnings_warn_count: int = 0,
) -> dict[str, Any]:
    """Compute compact Decimal breadth summary across the scanned universe."""
    smap = sector_map or NIFTY50_SECTOR_MAP
    q2 = Decimal("0.01")
    avail = [t for t in tech_map.values() if t.get("available")]
    total_avail = len(avail)
    sma50_flags = [t["above_sma50"] for t in avail if t.get("above_sma50") is not None]
    sma200_flags = [t["above_sma200"] for t in avail if t.get("above_sma200") is not None]
    pct_50 = (
        str(
            (Decimal(sum(1 for f in sma50_flags if f)) * Decimal("100") / Decimal(len(sma50_flags)))
            .quantize(q2, rounding=ROUND_HALF_UP)
        )
        if sma50_flags
        else None
    )
    pct_200 = (
        str(
            (
                Decimal(sum(1 for f in sma200_flags if f))
                * Decimal("100")
                / Decimal(len(sma200_flags))
            ).quantize(q2, rounding=ROUND_HALF_UP)
        )
        if sma200_flags
        else None
    )
    sector_scores: dict[str, list[Decimal]] = {}
    for sym, t in tech_map.items():
        sc = t.get("momentum_score_63d")
        if sc is None:
            continue
        sec = smap.get(sym, "UNKNOWN")
        sector_scores.setdefault(sec, []).append(Decimal(str(sc)))
    top_sectors = sorted(
        [
            {
                "sector": sec,
                "avg_momentum": str(
                    (sum(vals, Decimal("0")) / Decimal(len(vals))).quantize(
                        Decimal("0.0001"), rounding=ROUND_HALF_UP
                    )
                ),
                "count": len(vals),
            }
            for sec, vals in sector_scores.items()
        ],
        key=lambda x: (-Decimal(x["avg_momentum"]), x["sector"]),
    )[:5]
    return {
        "universe_name": universe_name,
        "total_symbols": len(tech_map),
        "available_symbols": total_avail,
        "pct_above_sma50": pct_50,
        "pct_above_sma200": pct_200,
        "top_sectors_by_momentum": top_sectors,
        "shortlisted_count": shortlisted_count,
        "earnings_within_15d_count": earnings_warn_count,
    }


def _fetch_open_position_symbols(db_dsn: str) -> list[str]:
    try:
        import psycopg

        with psycopg.connect(db_dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT symbol FROM paper_positions WHERE status = 'OPEN' "
                    "ORDER BY symbol ASC"
                )
                return [str(r[0]).upper() for r in cur.fetchall()]
    except Exception:
        return []


def _select_shortlist(
    tech_map: dict[str, dict[str, Any]],
    *,
    open_symbols: list[str],
    top_n: int = SHORTLIST_TOP_N,
) -> list[str]:
    """Select Top-N clean momentum leaders plus any currently open paper_positions."""
    clean: list[tuple[int, str]] = []
    for sym, t in tech_map.items():
        if not t.get("available"):
            continue
        rank = t.get("momentum_rank")
        if rank is None:
            continue
        if t.get("above_sma100") is False:
            continue
        adv_raw = t.get("adv_20d_crore")
        if adv_raw is not None and Decimal(str(adv_raw)) < MIN_SCAN_ADV_CRORE:
            continue
        vol_raw = t.get("ann_vol_20d")
        if vol_raw is not None and Decimal(str(vol_raw)) > MAX_SCAN_ANN_VOL:
            continue
        clean.append((int(rank), sym))
    clean.sort(key=lambda kv: (kv[0], kv[1]))
    chosen = [sym for _, sym in clean[:top_n]]
    for osym in open_symbols:
        if osym not in chosen:
            chosen.append(osym)
    return chosen


def write_antigravity_context_packet(
    *,
    trade_date: str,
    symbols: list[str],
    financials_by_sym: dict[str, Any],
    catalysts_by_sym: dict[str, Any],
    lessons_by_sym: dict[str, Any],
    technicals_by_sym: dict[str, Any],
    vix_info: dict[str, Any],
    scorecards_by_sym: Optional[dict[str, Any]] = None,
    universe_breadth: Optional[dict[str, Any]] = None,
    fii_dii_flows: Optional[dict[str, Any]] = None,
    sector_rotation: Optional[dict[str, Any]] = None,
    macro_radar: Optional[list[dict[str, Any]]] = None,
    reports_dir: Optional[Path] = None,
    filename_suffix: Optional[str] = None,
) -> Path:
    """Write deterministic context packet JSON for Antigravity reasoning."""
    rdir = reports_dir or REPORTS_DIR
    rdir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{filename_suffix.upper()}" if filename_suffix else ""
    out_path = rdir / f"context_packet_{trade_date}{suffix}.json"
    packet: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trade_date": trade_date,
        "brain": "antigravity",
        "mode": "PAPER / HITL",
        "vix_regime": vix_info,
        "symbols": {
            sym: {
                "financials": financials_by_sym.get(sym, {}),
                "catalysts": catalysts_by_sym.get(sym, {}),
                "past_lessons": lessons_by_sym.get(sym, {}),
                "technicals": technicals_by_sym.get(sym, {}),
                "scorecard": (scorecards_by_sym or {}).get(sym, {}),
            }
            for sym in symbols
        },
    }
    if universe_breadth is not None:
        packet["universe_breadth"] = universe_breadth
    if fii_dii_flows is not None:
        packet["fii_dii_flows"] = fii_dii_flows
    if sector_rotation is not None:
        packet["sector_rotation"] = sector_rotation
    if macro_radar is not None:
        packet["macro_radar"] = macro_radar
    out_path.write_text(json.dumps(packet, indent=2, default=str), encoding="utf-8")
    return out_path


def build_upstream_config(config: Any) -> dict[str, Any]:
    """Build upstream TradingAgentsGraph config matching skopaq.cli.main._build_upstream_config."""
    from skopaq.llm import bridge_env_vars, build_llm_map
    from skopaq.llm.model_tier import GEMINI_FLASH

    bridge_env_vars(config)

    is_crypto = getattr(config, "asset_class", "equity") == "crypto"
    upstream: dict[str, Any] = {
        "results_dir": str(REPO_ROOT / "results"),
        "data_cache_dir": str(REPO_ROOT / ".cache" / "data"),
        "llm_provider": "google",
        "deep_think_llm": GEMINI_FLASH,
        "quick_think_llm": GEMINI_FLASH,
        "backend_url": None,
        "max_debate_rounds": getattr(config, "max_debate_rounds", 1),
        "max_risk_discuss_rounds": getattr(config, "max_risk_discuss_rounds", 1),
        "google_thinking_level": getattr(config, "google_thinking_level", None) or None,
        "max_recur_limit": 100,
        "asset_class": getattr(config, "asset_class", "equity"),
        "data_vendors": {
            "core_stock_apis": "yfinance" if is_crypto else "indstocks,yfinance",
            "technical_indicators": "yfinance",
            "fundamental_data": "yfinance",
            "news_data": "yfinance",
        },
        "yfinance_symbol_suffix": "" if is_crypto else ".NS",
    }

    try:
        upstream["llm_map"] = build_llm_map(upstream)
    except Exception:
        pass
    return upstream


async def run_analysis_readonly(symbol: str, trade_date: str) -> dict[str, Any]:
    """Invoke SkopaqTradingGraph.analyze() strictly in read-only/paper mode."""
    from skopaq.config import SkopaqConfig
    from skopaq.graph.skopaq_graph import SkopaqTradingGraph

    config = SkopaqConfig()
    trading_mode = str(getattr(config, "trading_mode", "paper")).lower()
    assert trading_mode == "paper", (
        f"Refusing to run daily brief outside paper mode (SKOPAQ_TRADING_MODE={trading_mode!r})"
    )

    if not has_llm_api_key():
        return {
            "status": "SKIPPED_NO_LLM_KEY",
            "bull_case": (
                "Multi-agent analysis skipped because no LLM API key is configured in `.env`. "
                "Add one of `GOOGLE_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, "
                "`XAI_API_KEY`, or `OPENROUTER_API_KEY` (or their `SKOPAQ_` equivalents) to run."
            ),
            "bear_case": "Multi-agent analysis skipped (no LLM API key configured in `.env`).",
            "signal": "HOLD (paper-only; analysis not executed)",
            "invalidation": "N/A — pending LLM analysis run",
            "duration_seconds": 0.0,
            "error": "No LLM API key configured in .env",
        }

    executor = ReadOnlyNullExecutor()
    assert not hasattr(executor, "order_router"), "Live order adapter must not be attached."
    upstream_config = build_upstream_config(config)

    graph = SkopaqTradingGraph(
        upstream_config=upstream_config,
        executor=executor,  # type: ignore[arg-type]
        debug=False,
        memory_store=None,
    )
    result = await graph.analyze(symbol=symbol, trade_date=trade_date)

    # Assert execution was never triggered
    assert result.execution is None, "Read-only analyze() must never return an execution."

    if result.error:
        return {
            "status": "ERROR",
            "bull_case": f"Analysis failed: {result.error}",
            "bear_case": f"Analysis failed: {result.error}",
            "signal": "HOLD (paper-only; analysis error)",
            "invalidation": "N/A",
            "duration_seconds": result.duration_seconds,
            "error": result.error,
        }

    state = result.agent_state or {}
    debate = state.get("investment_debate_state") or {}
    bull_case = (
        str(debate.get("bull_history") or "").strip()
        or str(state.get("fundamentals_report") or "").strip()
        or "No explicit bull-case narrative returned."
    )
    bear_case = (
        str(debate.get("bear_history") or "").strip()
        or str(state.get("sentiment_report") or "").strip()
        or "No explicit bear-case narrative returned."
    )

    sig = result.signal
    if sig is not None:
        stop_loss = getattr(sig, "stop_loss", None)
        entry_price = getattr(sig, "entry_price", None)
        target_price = getattr(sig, "target", None) or getattr(sig, "target_price", None)
        signal_str = f"{sig.action} (confidence={sig.confidence}%, paper-only)"
        invalidation_str = str(stop_loss) if stop_loss is not None else "Not specified by agent"
        signal_action = str(sig.action).upper()
    else:
        entry_price = None
        stop_loss = None
        target_price = None
        signal_action = "HOLD"
        signal_str = f"HOLD (paper-only; raw={result.raw_decision[:160]})"
        invalidation_str = "Not specified"

    return {
        "status": "OK",
        "bull_case": bull_case[:2500],
        "bear_case": bear_case[:2500],
        "signal": signal_str,
        "signal_action": signal_action,
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "target_price": target_price,
        "invalidation": invalidation_str,
        "duration_seconds": result.duration_seconds,
        "error": None,
    }


def render_symbol_section(
    symbol: str,
    financials: dict[str, Any],
    catalysts: dict[str, Any],
    analysis: dict[str, Any],
) -> str:
    lines: list[str] = [f"## {symbol}", ""]

    # 1. Verified XBRL Financials table
    lines.append("### 1. Verified XBRL Financials (INR Crores)")
    lines.append("")
    records = financials.get("records") or []
    growth = financials.get("growth_metrics") or {}
    if records:
        lines.append(
            "| Period End | Revenue (Cr) | PAT (Cr) | EBITDA (Cr) | D/E Ratio | Source File |"
        )
        lines.append("|---|---:|---:|---:|---:|---|")
        for r in records:
            lines.append(
                f"| {r.get('period_end')} | {r.get('revenue_cr') or 'N/A'} | "
                f"{r.get('pat_cr') or 'N/A'} | {r.get('ebitda_cr') or 'N/A'} | "
                f"{r.get('debt_equity_ratio') or 'N/A'} | `{r.get('source_file')}` |"
            )
    else:
        lines.append("_No verified XBRL filings found in `quarterly_financials`._")
    lines.append("")
    lines.append(
        "**Growth Metrics:** "
        f"Revenue QoQ: `{growth.get('revenue_qoq_pct') or 'N/A'}%` | "
        f"PAT QoQ: `{growth.get('pat_qoq_pct') or 'N/A'}%` | "
        f"Revenue YoY: `{growth.get('revenue_yoy_pct') or 'N/A'}%` | "
        f"PAT YoY: `{growth.get('pat_yoy_pct') or 'N/A'}%`"
    )
    warnings = financials.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("**Data Warnings:**")
        for w in warnings:
            lines.append(f"- {w}")
    lines.append("")

    # 2. Fresh Catalysts
    lines.append("### 2. Fresh Catalysts")
    lines.append("")
    items = catalysts.get("items") or []
    if items:
        for idx, item in enumerate(items, 1):
            title = item.get("title") or "Untitled"
            url = item.get("url") or ""
            source = item.get("source") or "unknown"
            published_at = item.get("published_at") or "N/A"
            fetched_at = item.get("fetched_at") or "N/A"
            lines.append(
                f"{idx}. **{title}** — [{source}]({url})  \n"
                f"   Published (UTC): `{published_at}` | Fetched (UTC): `{fetched_at}`"
            )
    else:
        lines.append("_No fresh catalysts found within the lookback window._")
    lines.append("")

    # 3. Multi-Agent Bull Case vs. Bear Case synthesis
    lines.append("### 3. Multi-Agent Bull Case vs. Bear Case")
    lines.append("")
    lines.append(
        f"**Analysis Status:** `{analysis.get('status')}` "
        f"(duration: `{analysis.get('duration_seconds')}s`)"
    )
    lines.append("")
    lines.append("**Bull Case:**")
    lines.append(analysis.get("bull_case", ""))
    lines.append("")
    lines.append("**Bear Case:**")
    lines.append(analysis.get("bear_case", ""))
    lines.append("")

    # 4. Paper-only signal and invalidation level
    lines.append("### 4. Paper-Only Signal & Invalidation Level")
    lines.append("")
    lines.append(f"- **Signal:** {analysis.get('signal')}")
    lines.append(f"- **Invalidation Level:** `{analysis.get('invalidation')}`")
    lines.append("- **Execution Mode:** `PAPER / READ-ONLY` (no live adapter attached)")
    lines.append("")
    return "\n".join(lines)


DEFAULT_WATCHLIST = "RELIANCE,TCS,INFY,HDFCBANK,ICICIBANK"


def parse_symbols(raw: str) -> list[str]:
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate a daily read-only/paper market intelligence brief."
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default=None,
        help=f"Comma-separated NSE symbols (default: {DEFAULT_WATCHLIST})",
    )
    parser.add_argument(
        "--symbol",
        type=str,
        default=None,
        help="Single NSE symbol override (writes context_packet_YYYY-MM-DD_<SYM>.json).",
    )
    parser.add_argument(
        "--universe",
        choices=tuple(UNIVERSES.keys()),
        default=None,
        help="Named universe preset (default from SKOPAQ_SCAN_UNIVERSE or 'nifty50').",
    )
    parser.add_argument(
        "--skip-crawl",
        action="store_true",
        help="Skip the catalyst_worker discovery/fetch cycle.",
    )
    parser.add_argument(
        "--record-paper",
        action="store_true",
        help="Pass clean BUY/SELL signals through RiskCage into paper_positions.",
    )
    parser.add_argument(
        "--require-approval",
        action="store_true",
        help="Queue Risk-Cage-approved setups in paper_proposals (PENDING) instead of opening.",
    )
    parser.add_argument(
        "--brain",
        choices=("auto", "antigravity", "api"),
        default="auto",
        help="Reasoning mode: 'auto' picks 'antigravity' when no external LLM key is set.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv(REPO_ROOT / ".env", override=False)
    args = build_arg_parser().parse_args(argv)
    explicit_single = bool(args.symbol and args.symbol.strip())
    universe_name = (
        args.universe or os.environ.get("SKOPAQ_SCAN_UNIVERSE", "nifty50").strip().lower()
    )
    if explicit_single:
        scan_symbols = parse_symbols(args.symbol)
        universe_name = "single"
    elif args.symbols is not None:
        scan_symbols = parse_symbols(args.symbols)
        universe_name = "custom"
    elif universe_name in UNIVERSES:
        scan_symbols = list(UNIVERSES[universe_name])
    else:
        scan_symbols = list(WATCHLIST5_SYMBOLS)
        universe_name = "watchlist5"
    if not scan_symbols:
        print("No valid symbols provided.", file=sys.stderr)
        return 1
    symbols = scan_symbols
    packet_suffix = (
        symbols[0]
        if (explicit_single or (args.symbols is not None and len(symbols) == 1))
        else None
    )

    db_dsn = os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    now_utc = datetime.now(timezone.utc)
    trade_date = now_utc.strftime("%Y-%m-%d")

    # Step A: Optional catalyst_worker cycle
    crawl_stats = RunStats()
    if not args.skip_crawl:
        candidates = discover_candidates(symbols, db_dsn, crawl_stats)
        rows = asyncio.run(fetch_candidates(candidates, crawl_stats))
        persist_rows(db_dsn, rows, crawl_stats)

    # Step B & C: Pull verified DB context + pick brain ('auto' -> antigravity if no API key)
    selected_brain = args.brain
    if selected_brain == "auto":
        selected_brain = "api" if has_llm_api_key() else "antigravity"

    if selected_brain == "antigravity":
        tech_map = {sym: _compute_symbol_technicals(sym) for sym in symbols}
        # Rank entire scanned universe deterministically by normalized momentum score
        ranked_syms = sorted(
            [
                (s, Decimal(t["momentum_score_63d"]))
                for s, t in tech_map.items()
                if t.get("momentum_score_63d") is not None
            ],
            key=lambda kv: (-kv[1], kv[0]),
        )
        for rank_idx, (s, _sc) in enumerate(ranked_syms, 1):
            tech_map[s]["momentum_rank"] = rank_idx

        # For wide scans (> SHORTLIST_TOP_N), enrich only Top-8 clean leaders + open positions
        if len(symbols) > SHORTLIST_TOP_N:
            open_syms = _fetch_open_position_symbols(db_dsn)
            shortlisted = _select_shortlist(tech_map, open_symbols=open_syms, top_n=SHORTLIST_TOP_N)
            if not shortlisted:
                shortlisted = [s for s, _ in ranked_syms[:SHORTLIST_TOP_N]] or symbols[
                    :SHORTLIST_TOP_N
                ]
        else:
            shortlisted = list(symbols)

        if not args.skip_crawl:
            for sym in shortlisted:
                fin_chk = get_verified_financials(sym, quarters=1)
                if fin_chk.get("quarters_returned", 0) == 0:
                    sync_company_financials(sym, db_dsn=db_dsn)
                fetch_bse_company_pdfs(sym, max_pdfs=2, db_dsn=db_dsn)
        fin_map = {sym: get_verified_financials(sym, quarters=4) for sym in shortlisted}
        cat_map = {sym: get_fresh_catalysts(sym, max_age_hours=72, limit=10) for sym in shortlisted}
        les_map = {sym: get_past_lessons(sym, limit=5) for sym in shortlisted}
        nsei_status = _compute_nsei_regime_status()
        scorecard_map = {
            sym: build_stock_scorecard(
                sym,
                db_dsn=db_dsn,
                technicals=tech_map.get(sym),
                nsei_bullish=nsei_status.get("bullish_sma200"),
            )
            for sym in shortlisted
        }
        earn_warn_count = sum(
            1
            for sc in scorecard_map.values()
            if bool((sc.get("valuation") or {}).get("earnings_within_15_trading_days"))
        )
        breadth = compute_universe_breadth(
            tech_map,
            universe_name=universe_name,
            shortlisted_count=len(shortlisted),
            earnings_warn_count=earn_warn_count,
        )
        reg = get_current_regime()
        vix_info = {
            "regime": reg.regime,
            "vix_value": str(reg.vix_value) if reg.vix_value is not None else None,
            "risk_multiplier": str(reg.risk_multiplier),
            "min_rr": str(reg.min_rr),
            "source": reg.source,
            "nsei_regime": nsei_status,
        }
        if not args.skip_crawl:
            fetch_and_store_daily_flows(db_dsn=db_dsn)
        fii_dii_summary = get_flow_regime_summary(db_dsn=db_dsn)
        sector_rot_summary: Optional[dict[str, Any]] = None
        macro_list: Optional[list[dict[str, Any]]] = None
        try:
            from extensions.macro_sector_radar import build_macro_sector_radar

            radar = build_macro_sector_radar(
                use_cache=True,
                allow_network=not args.skip_crawl,
            )
            sector_rot_summary = {
                "as_of_date": radar.get("as_of_date"),
                "top_leaders": radar.get("top_leaders", []),
                "bottom_laggards": radar.get("bottom_laggards", []),
            }
            macro_list = radar.get("macro_drivers", [])
        except Exception:
            pass
        packet_path = write_antigravity_context_packet(
            trade_date=trade_date,
            symbols=shortlisted,
            financials_by_sym=fin_map,
            catalysts_by_sym=cat_map,
            lessons_by_sym=les_map,
            technicals_by_sym=tech_map,
            vix_info=vix_info,
            scorecards_by_sym=scorecard_map,
            universe_breadth=breadth,
            fii_dii_flows=fii_dii_summary,
            sector_rotation=sector_rot_summary,
            macro_radar=macro_list,
            filename_suffix=packet_suffix,
        )
        sym_word = "symbol" if len(shortlisted) == 1 else "symbols"
        _deliver(
            f"[CONTEXT PACKET READY] Antigravity brain packet written for "
            f"{len(shortlisted)} {sym_word} (scanned {len(symbols)} in {universe_name}): "
            f"{', '.join(shortlisted)} -> {packet_path.name} "
            f"(VIX={reg.regime} {reg.vix_value})."
        )
        print(f"Context packet written to: {packet_path}")
        return 0

    ledger = PaperLedger(db_dsn=db_dsn) if args.record_paper else None
    sections: list[str] = []
    for sym in symbols:
        financials = get_verified_financials(sym, quarters=4)
        catalysts = get_fresh_catalysts(sym, max_age_hours=72, limit=10)
        analysis = asyncio.run(run_analysis_readonly(sym, trade_date))
        if ledger is not None and analysis.get("signal_action") in ("BUY", "SELL"):
            entry = analysis.get("entry_price")
            stop = analysis.get("stop_loss")
            target = analysis.get("target_price")
            if entry is not None and stop is not None and target is not None:
                thesis_payload = {
                    "trade_date": trade_date,
                    "signal": analysis["signal"],
                    "bull_case": analysis["bull_case"],
                    "bear_case": analysis["bear_case"],
                }
                if args.require_approval:
                    ok, prop_id, msg = enqueue_proposal(
                        symbol=sym,
                        side=analysis["signal_action"],
                        entry_price=Decimal(str(entry)),
                        stop_loss=Decimal(str(stop)),
                        target_price=Decimal(str(target)),
                        thesis_snapshot=thesis_payload,
                        db_dsn=db_dsn,
                    )
                    analysis["paper_ledger"] = (
                        f"PENDING_APPROVAL (proposal_id={prop_id})"
                        if ok
                        else f"REJECTED ({msg})"
                    )
                else:
                    opened = ledger.open_position(
                        symbol=sym,
                        side=analysis["signal_action"],
                        entry_price=Decimal(str(entry)),
                        stop_loss=Decimal(str(stop)),
                        target_price=Decimal(str(target)),
                        thesis_snapshot=thesis_payload,
                    )
                    analysis["paper_ledger"] = (
                        f"APPROVED (position_id={opened.position_id}, qty={opened.decision.qty})"
                        if opened.decision.approved
                        else f"REJECTED ({opened.decision.reason})"
                    )
        sections.append(render_symbol_section(sym, financials, catalysts, analysis))

    # Step D: Write timestamped Markdown report
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"brief_{trade_date}.md"

    header = [
        f"# Daily Research Brief — {trade_date}",
        "",
        f"- **Generated (UTC):** `{now_utc.isoformat()}`",
        f"- **Symbols:** {', '.join(symbols)}",
        "- **Mode:** `PAPER / READ-ONLY` (live order execution disabled)",
    ]
    if not args.skip_crawl:
        header.append(
            f"- **Catalyst Crawl:** scanned={crawl_stats.rss_scanned}, "
            f"matches={crawl_stats.watchlist_matches}, "
            f"skipped={crawl_stats.skipped_existing}, "
            f"fetched={crawl_stats.fetched_ok}, "
            f"rejected={crawl_stats.rejected_blocked_or_empty}, "
            f"inserted={crawl_stats.rows_inserted}"
        )
    else:
        header.append("- **Catalyst Crawl:** skipped (`--skip-crawl`)")
    header.append("")

    content = "\n".join(header) + "\n" + "\n---\n\n".join(sections)
    report_path.write_text(content, encoding="utf-8")
    print(f"Report written to: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
