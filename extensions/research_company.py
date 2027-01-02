"""On-demand 'Research Any NSE Company' forensic & institutional research engine.

Works for ANY NSE-listed equity (even outside NIFTY 50). Strictly Decimal math,
16:00 IST completed-session EOD cutoff, read-only toward brokers, and provenance-tagged.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import psycopg
import redis

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.auto_fundamentals import sync_company_financials  # noqa: E402
from extensions.backtest_wfa import _load_or_fetch_csv  # noqa: E402
from extensions.bse_filings_fetcher import fetch_bse_company_pdfs  # noqa: E402
from extensions.concall_ingest import get_concall_documents_for_mcp  # noqa: E402
from extensions.data_mcp_server import get_fresh_catalysts, get_verified_financials  # noqa: E402
from extensions.fundamental_insights import build_stock_scorecard  # noqa: E402
from extensions.macro_sector_radar import get_sector_quadrant_for_sector  # noqa: E402
from extensions.peer_comparison import compare_company_peers  # noqa: E402
from extensions.shp_ingest import get_shp_signal  # noqa: E402
from extensions.universe import NIFTY50_SECTOR_MAP  # noqa: E402

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
REPORTS_DIR = REPO_ROOT / "reports"
CACHE_PREFIX = "skopaq:research:"
CACHE_TTL_SECONDS = 21600  # 6 hours

SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,20}$")
TWO_DP = Decimal("0.01")
FOUR_DP = Decimal("0.0001")
ZERO = Decimal("0")
HUNDRED = Decimal("100")
CRORE = Decimal("10000000")

FINANCIAL_SECTORS = frozenset({"BANKING", "NBFC", "INSURANCE"})


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _q4(val: Decimal) -> Decimal:
    return val.quantize(FOUR_DP, rounding=ROUND_HALF_UP)


def _to_dec(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def validate_symbol(raw: str) -> str:
    sym = (raw or "").strip().upper()
    if not SYMBOL_RE.match(sym):
        raise ValueError(f"Invalid NSE symbol: {raw!r}")
    return sym


def evaluate_cashflow_quality(
    *,
    sector: str,
    ocf_cr: Optional[Decimal],
    pat_cr: Optional[Decimal],
) -> dict[str, Any]:
    """Evaluate OCF / PAT forensic earnings quality (exempt for banks/NBFCs/insurers)."""
    if sector.upper() in FINANCIAL_SECTORS:
        return {
            "status": "N/A (BANKING)",
            "grade": "NO_DATA",
            "ocf_to_pat_ratio": None,
            "reason": "OCF/PAT is structurally non-comparable for financial lenders/insurers.",
        }
    if ocf_cr is None or pat_cr is None or pat_cr <= ZERO:
        return {
            "status": "NO_DATA",
            "grade": "NO_DATA",
            "ocf_to_pat_ratio": None,
            "reason": "Operating cash flow or positive PAT missing for latest period.",
        }
    ratio = _q2(ocf_cr / pat_cr)
    if ratio >= Decimal("0.85"):
        return {
            "status": "GREEN",
            "grade": "GREEN",
            "ocf_to_pat_ratio": str(ratio),
            "reason": f"Strong cash conversion: OCF/PAT = {ratio}x (>= 0.85x).",
        }
    if ratio >= Decimal("0.60"):
        return {
            "status": "YELLOW",
            "grade": "YELLOW",
            "ocf_to_pat_ratio": str(ratio),
            "reason": f"Moderate cash conversion: OCF/PAT = {ratio}x (0.60x–0.85x).",
        }
    return {
        "status": "RED (PAPER_PROFIT_RISK)",
        "grade": "RED",
        "ocf_to_pat_ratio": str(ratio),
        "reason": f"Weak cash conversion: OCF/PAT = {ratio}x (< 0.60x paper-profit risk).",
    }


def evaluate_growth_trajectory(rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    """Classify revenue/PAT trajectory from DB rows ordered period_end DESC."""
    if len(rows) < 2:
        return {"label": "INSUFFICIENT_DATA", "rev_qoq_pct": None, "pat_qoq_pct": None}
    rev0, pat0 = _to_dec(rows[0][1]), _to_dec(rows[0][2])
    rev1, pat1 = _to_dec(rows[1][1]), _to_dec(rows[1][2])
    rq = _q2(((rev0 - rev1) / rev1) * HUNDRED) if (rev0 is not None and rev1 and rev1 > 0) else None
    pq = _q2(((pat0 - pat1) / pat1) * HUNDRED) if (pat0 is not None and pat1 and pat1 > 0) else None

    if (rq is not None and rq < ZERO) and (pq is not None and pq < ZERO):
        label = "CONTRACTING"
    elif (rq is not None and rq >= Decimal("10")) or (pq is not None and pq >= Decimal("15")):
        label = "ACCELERATING"
    elif (rq is not None and rq >= ZERO) and (pq is not None and pq >= ZERO):
        label = "STEADY"
    else:
        label = "DECELERATING"
    return {
        "label": label,
        "rev_qoq_pct": str(rq) if rq is not None else None,
        "pat_qoq_pct": str(pq) if pq is not None else None,
    }


def evaluate_margin_discipline(rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    """Compare latest operating & net margins against trailing 4-quarter average."""
    op_ms: list[Decimal] = []
    net_ms: list[Decimal] = []
    for r in rows[:4]:
        rev, pat, ebitda = _to_dec(r[1]), _to_dec(r[2]), _to_dec(r[3])
        if rev is not None and rev > ZERO:
            if ebitda is not None:
                op_ms.append(_q2((ebitda / rev) * HUNDRED))
            if pat is not None:
                net_ms.append(_q2((pat / rev) * HUNDRED))
    if not net_ms:
        return {
            "label": "NO_DATA",
            "latest_op_margin_pct": None,
            "avg_op_margin_pct": None,
            "latest_net_margin_pct": None,
            "avg_net_margin_pct": None,
        }
    avg_net = _q2(sum(net_ms, ZERO) / Decimal(len(net_ms)))
    latest_net = net_ms[0]
    latest_op = op_ms[0] if op_ms else None
    avg_op = _q2(sum(op_ms, ZERO) / Decimal(len(op_ms))) if op_ms else None

    diff = latest_net - avg_net
    if diff >= Decimal("1.00"):
        label = "EXPANDING"
    elif diff <= Decimal("-1.00"):
        label = "COMPRESSING"
    else:
        label = "STABLE"
    return {
        "label": label,
        "latest_op_margin_pct": str(latest_op) if latest_op is not None else None,
        "avg_op_margin_pct": str(avg_op) if avg_op is not None else None,
        "latest_net_margin_pct": str(latest_net),
        "avg_net_margin_pct": str(avg_net),
    }


def compute_relative_strength(
    stock_closes: list[tuple[date, Decimal]],
    bench_closes: list[tuple[date, Decimal]],
) -> dict[str, Any]:
    """Compute 63d (3M) and 126d (6M) stock return minus ^NSEI return in Decimal."""
    s_map = dict(stock_closes)
    b_map = dict(bench_closes)
    common = sorted(set(s_map.keys()) & set(b_map.keys()))
    if len(common) < 2:
        return {"rs_63d_pct": None, "rs_126d_pct": None}

    def _excess(lb: int) -> Optional[str]:
        if len(common) <= lb:
            return None
        d_now, d_old = common[-1], common[-(lb + 1)]
        s0, s1 = s_map[d_old], s_map[d_now]
        b0, b1 = b_map[d_old], b_map[d_now]
        if s0 <= ZERO or b0 <= ZERO:
            return None
        sr = ((s1 - s0) / s0) * HUNDRED
        br = ((b1 - b0) / b0) * HUNDRED
        return str(_q2(sr - br))

    return {"rs_63d_pct": _excess(63), "rs_126d_pct": _excess(126)}


def classify_verdict(
    *,
    cf_quality: dict[str, Any],
    shp: dict[str, Any],
    earnings_within_15d: bool,
    rs_63d_pct: Optional[Decimal],
    scorecard_overall: str,
) -> tuple[str, list[str]]:
    takeaways: list[str] = []
    if cf_quality.get("grade") == "RED":
        takeaways.append(cf_quality["reason"])
        return "FORENSIC_RED_FLAG", takeaways
    if shp.get("grade") == "RED":
        takeaways.append(shp["reason"])
        return "FORENSIC_RED_FLAG", takeaways
    if earnings_within_15d:
        takeaways.append("Upcoming quarterly results within 15 trading days — high gap risk.")
        return "WAIT_EARNINGS_EVENT", takeaways
    if rs_63d_pct is not None and rs_63d_pct < Decimal("-5.00"):
        takeaways.append(f"Weak 3M relative strength vs ^NSEI ({rs_63d_pct}%).")
        return "STRETCHED_OR_WEAK_TREND", takeaways
    if scorecard_overall == "GREEN" or (rs_63d_pct is not None and rs_63d_pct >= Decimal("5.00")):
        takeaways.append("Constructive trend and clean forensic profile.")
        return "HIGH_CONVICTION_CANDIDATE", takeaways
    takeaways.append("Mixed setup — verify valuation and management guidance before sizing.")
    return "STRETCHED_OR_WEAK_TREND", takeaways


def _query_financial_rows(symbol: str, db_dsn: str) -> list[tuple[Any, ...]]:
    sql = """
        SELECT period_end, revenue, pat, ebitda, debt_equity_ratio,
               operating_cash_flow, free_cash_flow, total_debt, total_equity, data_source
        FROM quarterly_financials
        WHERE symbol = %s
        ORDER BY period_end DESC
        LIMIT 8
    """
    try:
        with psycopg.connect(db_dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (symbol,))
                return cur.fetchall()
    except Exception:
        return []


def research_company(
    symbol: str,
    *,
    db_dsn: Optional[str] = None,
    sync_external: bool = True,
    use_cache: bool = True,
    save_report: bool = True,
) -> dict[str, Any]:
    """Build complete forensic deep-research dossier for ANY NSE-listed symbol."""
    sym = validate_symbol(symbol)
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    rclient: Optional[redis.Redis] = None
    cache_key = f"{CACHE_PREFIX}{sym}"
    if use_cache and sync_external:
        try:
            rclient = redis.from_url(
                os.environ.get("REDIS_URL", DEFAULT_REDIS_URL),
                socket_connect_timeout=2,
                socket_timeout=2,
                decode_responses=True,
            )
            cached = rclient.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            rclient = None

    sector = NIFTY50_SECTOR_MAP.get(sym, "UNKNOWN")
    provenance_tags: set[str] = set()

    if sync_external:
        fin_sync = sync_company_financials(sym, db_dsn=dsn)
        if fin_sync.get("status") in ("OK", "CACHED_SKIP"):
            provenance_tags.add("YFINANCE_FALLBACK")
        bse_sync = fetch_bse_company_pdfs(sym, max_pdfs=2, db_dsn=dsn)
        if bse_sync.get("ingested", 0) > 0:
            provenance_tags.add("BSE_CONCALL_PDF")

    # EOD candles (strictly respecting 16:00 IST cutoff)
    stock_df = _load_or_fetch_csv(f"{sym}.NS", sym, 3) if sync_external else None
    nsei_df = _load_or_fetch_csv("^NSEI", "NSEI", 3) if sync_external else None

    def _df_to_closes(df: Any) -> list[tuple[date, Decimal]]:
        if df is None or getattr(df, "empty", True):
            return []
        out: list[tuple[date, Decimal]] = []
        for idx, row in df.tail(160).iterrows():
            dt = idx.date() if hasattr(idx, "date") else date.fromisoformat(str(idx)[:10])
            c = _to_dec(row.get("Close"))
            if c is not None and c > ZERO:
                out.append((dt, _q2(c)))
        return out

    s_closes = _df_to_closes(stock_df)
    b_closes = _df_to_closes(nsei_df)
    rs = compute_relative_strength(s_closes, b_closes)

    # Technical snapshot
    last_close = str(s_closes[-1][1]) if s_closes else None
    adv_cr: Optional[str] = None
    atr_14: Optional[str] = None
    if stock_df is not None and not getattr(stock_df, "empty", True) and len(stock_df) >= 20:
        t20 = stock_df.tail(20)
        vals = [
            (_to_dec(r["Close"]) or ZERO) * Decimal(str(int(r["Volume"]) if r["Volume"] == r["Volume"] else 0))  # noqa: E501
            for _, r in t20.iterrows()
        ]
        adv_cr = str(_q2((sum(vals, ZERO) / Decimal(len(vals))) / CRORE))
        trs: list[Decimal] = []
        for i in range(len(stock_df) - 14, len(stock_df)):
            if i < 1:
                continue
            h = _to_dec(stock_df["High"].iloc[i]) or ZERO
            lo = _to_dec(stock_df["Low"].iloc[i]) or ZERO
            pc = _to_dec(stock_df["Close"].iloc[i - 1]) or ZERO
            trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
        if trs:
            atr_14 = str(_q2(sum(trs, ZERO) / Decimal(len(trs))))

    fin_rows = _query_financial_rows(sym, dsn)
    for r in fin_rows:
        if r[9]:
            provenance_tags.add(str(r[9]))

    latest_ocf = _to_dec(fin_rows[0][5]) if fin_rows else None
    latest_fcf = _to_dec(fin_rows[0][6]) if fin_rows else None
    latest_de = _to_dec(fin_rows[0][4]) if fin_rows else None
    latest_pat_cr = (
        _q2(_to_dec(fin_rows[0][2]) / CRORE)
        if (fin_rows and _to_dec(fin_rows[0][2]) is not None)
        else None
    )

    cf_quality = evaluate_cashflow_quality(sector=sector, ocf_cr=latest_ocf, pat_cr=latest_pat_cr)
    growth_traj = evaluate_growth_trajectory(fin_rows)
    margins = evaluate_margin_discipline(fin_rows)
    shp = get_shp_signal(sym, db_dsn=dsn)
    scorecard = build_stock_scorecard(sym, db_dsn=dsn)
    financials = get_verified_financials(sym, quarters=4)
    catalysts = get_fresh_catalysts(sym, max_age_hours=72, limit=8)
    concalls = get_concall_documents_for_mcp(sym, max_docs=2, db_dsn=dsn)
    if concalls.get("doc_count", 0) > 0:
        provenance_tags.add("BSE_CONCALL_PDF")
    peer_comp = compare_company_peers(
        sym,
        db_dsn=dsn,
        use_cache=use_cache,
        allow_network=sync_external,
    )
    sector_quad = get_sector_quadrant_for_sector(sector)

    earn_15d = bool((scorecard.get("valuation") or {}).get("earnings_within_15_trading_days"))
    verdict, takeaways = classify_verdict(
        cf_quality=cf_quality,
        shp=shp,
        earnings_within_15d=earn_15d,
        rs_63d_pct=_to_dec(rs.get("rs_63d_pct")),
        scorecard_overall=scorecard.get("overall_grade", "NO_DATA"),
    )
    takeaways.extend(
        [
            f"Growth trajectory: {growth_traj['label']} (QoQ Rev {growth_traj['rev_qoq_pct']}%, "
            f"PAT {growth_traj['pat_qoq_pct']}%).",
            f"Margin discipline: {margins['label']} (Net {margins['latest_net_margin_pct']}% vs "
            f"4Q avg {margins['avg_net_margin_pct']}%).",
            f"Smart-money SHP: {shp['status']} ({shp['grade']}).",
        ]
    )

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dossier: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbol": sym,
        "sector": sector,
        "verdict": verdict,
        "takeaways": takeaways[:5],
        "provenance": sorted(provenance_tags),
        "technicals": {
            "last_close": last_close,
            "adv_20d_crore": adv_cr,
            "atr_14": atr_14,
            **rs,
        },
        "forensics": {
            "cashflow_quality": cf_quality,
            "growth_trajectory": growth_traj,
            "margin_discipline": margins,
            "balance_sheet": {
                "debt_equity_ratio": str(latest_de) if latest_de is not None else None,
                "free_cash_flow_cr": str(latest_fcf) if latest_fcf is not None else None,
                "free_cash_flow_positive": (latest_fcf > ZERO) if latest_fcf is not None else None,
                "promoter_pledge_pct": shp.get("promoter_pledge_pct"),
                "shp_status": shp.get("status"),
            },
        },
        "scorecard": scorecard,
        "financials": financials,
        "smart_money": shp,
        "delivery": scorecard.get("delivery"),
        "peer_comparison": peer_comp,
        "sector_quadrant": sector_quad,
        "catalysts": catalysts,
        "concalls": concalls,
    }

    if save_report:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = REPORTS_DIR / f"company_research_{sym}_{today_str}.json"
        out_path.write_text(json.dumps(dossier, indent=2, default=str), encoding="utf-8")
        dossier["report_path"] = str(out_path)

    if rclient is not None:
        try:
            rclient.setex(cache_key, CACHE_TTL_SECONDS, json.dumps(dossier, default=str))
        except Exception:
            pass
    return dossier


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="On-demand forensic research for any NSE stock.")
    parser.add_argument("--symbol", required=True, help="NSE equity symbol (e.g. TCS, BEL, TRENT)")
    parser.add_argument("--no-cache", action="store_true", help="Bypass 6h Redis cache.")
    args = parser.parse_args(argv)

    dossier = research_company(args.symbol, use_cache=not args.no_cache)
    print(f"=== FORENSIC DOSSIER: {dossier['symbol']} ({dossier['sector']}) ===")
    print(f"Verdict: {dossier['verdict']}")
    print(f"Provenance: {', '.join(dossier['provenance']) or 'NONE'}")
    print(f"Cash-Flow Quality: {dossier['forensics']['cashflow_quality']['status']}")
    print(f"Growth: {dossier['forensics']['growth_trajectory']['label']}")
    print(f"Margins: {dossier['forensics']['margin_discipline']['label']}")
    print(f"RS vs ^NSEI: 3M={dossier['technicals']['rs_63d_pct']}% | 6M={dossier['technicals']['rs_126d_pct']}%")  # noqa: E501
    print(f"Concall PDFs: {dossier['concalls']['doc_count']}")
    print("Takeaways:")
    for t in dossier["takeaways"]:
        print(f"  - {t}")
    if dossier.get("report_path"):
        print(f"Saved: {dossier['report_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
