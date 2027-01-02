"""Deterministic Head-to-Head Competitor & Peer Benchmarking Engine (strictly Decimal).

Compares any NSE-listed company against 4-6 direct sector peers across valuation,
profitability, balance sheet, growth, relative strength vs ^NSEI, and delivery %.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import redis

from extensions.delivery_tracker import get_latest_delivery_signal
from extensions.fundamental_insights import (
    _query_xbrl_rows,
    compute_xbrl_metrics,
    fetch_valuation_metadata,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PEER_GROUPS_PATH = Path(__file__).resolve().parent / "peer_groups.json"
SECTOR_MAP_PATH = Path(__file__).resolve().parent / "sector_map.json"
HISTORICAL_DIR = REPO_ROOT / "data" / "historical"

DEFAULT_DB_DSN = "postgresql://trader:trader_dev_password@localhost:5433/market_intel"
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
CACHE_PREFIX = "skopaq:peers:"
INDUSTRY_PREFIX = "skopaq:industry:"
CACHE_TTL_SECONDS = 21600  # 6 hours

TWO_DP = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

SECTOR_TO_PEER_GROUP: dict[str, str] = {
    "IT": "IT_SERVICES",
    "BANKING": "PRIVATE_BANKS",
    "AUTO": "AUTO_OEM",
    "PHARMA": "PHARMA",
    "FMCG": "FMCG",
    "METALS": "METALS",
    "ENERGY": "ENERGY_OG",
    "POWER": "ENERGY_OG",
    "NBFC": "NBFC_FIN",
    "INSURANCE": "INSURANCE",
    "INFRA": "INFRA_CAPGOODS_DEFENCE",
    "DEFENCE": "INFRA_CAPGOODS_DEFENCE",
    "TELECOM": "TELECOM",
    "CEMENT": "CEMENT",
    "CONSUMER": "RETAIL_CONSUMER",
    "RETAIL": "RETAIL_CONSUMER",
    "CHEMICALS": "PORTS_LOGISTICS_CHEMICALS",
}


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _to_dec(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def decimal_median(values: list[Decimal]) -> Optional[Decimal]:
    """Compute exact Decimal median of a non-empty list."""
    clean = sorted(values)
    if not clean:
        return None
    n = len(clean)
    mid = n // 2
    if n % 2 == 1:
        return _q2(clean[mid])
    return _q2((clean[mid - 1] + clean[mid]) / Decimal("2"))


def compute_pe_vs_median_pct(
    target_pe: Optional[Decimal],
    peer_median_pe: Optional[Decimal],
) -> Optional[Decimal]:
    """Positive = trading at premium to peers; negative = trading at discount."""
    if target_pe is None or peer_median_pe is None or peer_median_pe <= ZERO:
        return None
    return _q2(((target_pe - peer_median_pe) / peer_median_pe) * HUNDRED)


def load_peer_groups() -> dict[str, list[str]]:
    try:
        raw = json.loads(PEER_GROUPS_PATH.read_text(encoding="utf-8"))
        return {str(k): [str(s).upper() for s in v] for k, v in raw.items()}
    except Exception:
        return {}


def load_sector_map() -> dict[str, str]:
    try:
        raw = json.loads(SECTOR_MAP_PATH.read_text(encoding="utf-8"))
        return {str(k).upper(): str(v).upper() for k, v in raw.items()}
    except Exception:
        return {}


def _lookup_yf_industry_cached(symbol: str, rclient: Optional[redis.Redis]) -> Optional[str]:
    key = f"{INDUSTRY_PREFIX}{symbol}"
    if rclient is not None:
        try:
            cached = rclient.get(key)
            if cached:
                return str(cached)
        except Exception:
            pass
    try:
        import yfinance as yf

        info = yf.Ticker(f"{symbol}.NS").info or {}
        ind = str(info.get("industry") or info.get("sector") or "").strip()
        if ind and rclient is not None:
            try:
                rclient.setex(key, 86400, ind)
            except Exception:
                pass
        return ind or None
    except Exception:
        return None


def resolve_peer_group(
    symbol: str,
    *,
    peer_groups: Optional[dict[str, list[str]]] = None,
    sector_map: Optional[dict[str, str]] = None,
    rclient: Optional[redis.Redis] = None,
    allow_network: bool = True,
) -> tuple[str, list[str]]:
    """Resolve peer cluster name and 4-6 direct NSE peer symbols (including target)."""
    sym = symbol.strip().upper()
    groups = peer_groups if peer_groups is not None else load_peer_groups()
    for group_name, members in groups.items():
        if sym in members:
            ordered = [sym] + [m for m in members if m != sym]
            return group_name, ordered[:6]

    smap = sector_map if sector_map is not None else load_sector_map()
    sector = smap.get(sym)
    if sector and sector in SECTOR_TO_PEER_GROUP:
        gname = SECTOR_TO_PEER_GROUP[sector]
        if gname in groups:
            ordered = [sym] + [m for m in groups[gname] if m != sym]
            return gname, ordered[:6]

    if allow_network:
        ind = (_lookup_yf_industry_cached(sym, rclient) or "").lower()
        ind_rules = (
            ("software", "IT_SERVICES"),
            ("information technology", "IT_SERVICES"),
            ("bank", "PRIVATE_BANKS"),
            ("auto", "AUTO_OEM"),
            ("pharma", "PHARMA"),
            ("drug", "PHARMA"),
            ("consumer", "FMCG"),
            ("steel", "METALS"),
            ("metal", "METALS"),
            ("oil", "ENERGY_OG"),
            ("energy", "ENERGY_OG"),
            ("cement", "CEMENT"),
            ("telecom", "TELECOM"),
            ("insurance", "INSURANCE"),
            ("credit", "NBFC_FIN"),
            ("aerospace", "INFRA_CAPGOODS_DEFENCE"),
            ("defense", "INFRA_CAPGOODS_DEFENCE"),
        )
        for token, gname in ind_rules:
            if token in ind and gname in groups:
                ordered = [sym] + [m for m in groups[gname] if m != sym]
                return gname, ordered[:6]

    # Final deterministic fallback: same sector_map peers or standalone
    if sector:
        same = [s for s, sec in smap.items() if sec == sector and s != sym][:5]
        if same:
            return f"SECTOR_{sector}", [sym] + same
    return "UNCLASSIFIED", [sym]


def _compute_rs_63d_from_csv(symbol: str, bench_closes: dict[date, Decimal]) -> Optional[Decimal]:
    if not bench_closes:
        return None
    matches = sorted(HISTORICAL_DIR.glob(f"{symbol.upper()}_*.csv"))
    if not matches:
        return None
    try:
        import pandas as pd

        df = pd.read_csv(matches[-1], index_col=0, parse_dates=True)
        if df is None or len(df) < 64:
            return None
        s_map: dict[date, Decimal] = {}
        for idx, val in df["Close"].tail(90).items():
            d = _to_dec(val)
            if d is not None and d > ZERO:
                dt = idx.date() if hasattr(idx, "date") else date.fromisoformat(str(idx)[:10])
                s_map[dt] = d
        common = sorted(set(s_map.keys()) & set(bench_closes.keys()))
        if len(common) < 64:
            return None
        d_now, d_old = common[-1], common[-64]
        sr = ((s_map[d_now] - s_map[d_old]) / s_map[d_old]) * HUNDRED
        br = ((bench_closes[d_now] - bench_closes[d_old]) / bench_closes[d_old]) * HUNDRED
        return _q2(sr - br)
    except Exception:
        return None


def _load_bench_closes() -> dict[date, Decimal]:
    matches = sorted(HISTORICAL_DIR.glob("NSEI_*.csv"))
    if not matches:
        return {}
    try:
        import pandas as pd

        df = pd.read_csv(matches[-1], index_col=0, parse_dates=True)
        out: dict[date, Decimal] = {}
        for idx, val in df["Close"].tail(120).items():
            d = _to_dec(val)
            if d is not None and d > ZERO:
                dt = idx.date() if hasattr(idx, "date") else date.fromisoformat(str(idx)[:10])
                out[dt] = d
        return out
    except Exception:
        return {}


def _score_peer_row(row: dict[str, Any], median_pe: Optional[Decimal]) -> Decimal:
    """Deterministic transparent composite score (higher = stronger relative setup)."""
    score = ZERO
    pe = _to_dec(row.get("pe_ratio"))
    if pe is not None and median_pe is not None and median_pe > ZERO:
        disc = ((median_pe - pe) / median_pe) * Decimal("20")
        score += max(Decimal("-20"), min(Decimal("20"), disc))
    roe = _to_dec(row.get("roe_pct"))
    if roe is not None:
        score += max(Decimal("-15"), min(Decimal("25"), roe))
    pat_yoy = _to_dec(row.get("pat_yoy_pct"))
    if pat_yoy is not None:
        score += max(Decimal("-20"), min(Decimal("25"), pat_yoy * Decimal("0.5")))
    rs = _to_dec(row.get("rs_63d_pct"))
    if rs is not None:
        score += max(Decimal("-25"), min(Decimal("25"), rs))
    de = _to_dec(row.get("debt_equity_ratio"))
    if de is not None and de > Decimal("1.50"):
        score -= Decimal("10")
    return _q2(score)


def _build_relative_edge_summary(
    symbol: str,
    group_name: str,
    rank: int,
    total: int,
    pe_vs_median_pct: Optional[Decimal],
    target_row: dict[str, Any],
) -> str:
    parts = [f"#{rank} of {total} in {group_name}"]
    if pe_vs_median_pct is not None:
        if pe_vs_median_pct < ZERO:
            parts.append(f"trades at {abs(pe_vs_median_pct)}% discount to peer median P/E")
        elif pe_vs_median_pct > ZERO:
            parts.append(f"trades at {pe_vs_median_pct}% premium to peer median P/E")
        else:
            parts.append("trades inline with peer median P/E")
    rs = _to_dec(target_row.get("rs_63d_pct"))
    if rs is not None:
        parts.append(f"3M RS vs ^NSEI {rs:+}%")
    roe = _to_dec(target_row.get("roe_pct"))
    if roe is not None:
        parts.append(f"ROE {roe}%")
    return " — ".join(parts[:2]) + (f" ({', '.join(parts[2:])})" if len(parts) > 2 else "")


def compare_company_peers(
    symbol: str,
    *,
    db_dsn: Optional[str] = None,
    use_cache: bool = True,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Compare target symbol head-to-head against its 4-6 direct NSE peers."""
    sym = symbol.strip().upper()
    dsn = db_dsn or os.environ.get("DB_DSN", DEFAULT_DB_DSN)
    rclient: Optional[redis.Redis] = None
    cache_key = f"{CACHE_PREFIX}{sym}"
    try:
        rclient = redis.from_url(
            os.environ.get("REDIS_URL", DEFAULT_REDIS_URL),
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        if use_cache:
            cached = rclient.get(cache_key)
            if cached:
                return json.loads(cached)
    except Exception:
        rclient = None

    group_name, peers = resolve_peer_group(sym, rclient=rclient, allow_network=allow_network)
    bench_closes = _load_bench_closes()

    rows: list[dict[str, Any]] = []
    for p_sym in peers:
        fin_rows = _query_xbrl_rows(p_sym, db_dsn=dsn)
        xbrl = compute_xbrl_metrics(fin_rows)
        val = (
            fetch_valuation_metadata(p_sym, use_cache=True)
            if allow_network
            else {
                "pe_ratio": None,
                "pb_ratio": None,
                "roe_pct": None,
                "distance_from_52w_high_pct": None,
            }
        )
        deliv = get_latest_delivery_signal(p_sym, db_dsn=dsn)
        rs_63 = _compute_rs_63d_from_csv(p_sym, bench_closes)
        rows.append(
            {
                "symbol": p_sym,
                "is_target": p_sym == sym,
                "pe_ratio": val.get("pe_ratio"),
                "pb_ratio": val.get("pb_ratio"),
                "roe_pct": val.get("roe_pct"),
                "revenue_yoy_pct": xbrl.get("revenue_yoy_pct"),
                "pat_yoy_pct": xbrl.get("pat_yoy_pct"),
                "net_margin_pct": xbrl.get("net_margin_pct"),
                "debt_equity_ratio": xbrl.get("debt_equity_ratio"),
                "rs_63d_pct": str(rs_63) if rs_63 is not None else None,
                "distance_from_52w_high_pct": val.get("distance_from_52w_high_pct"),
                "delivery_pct": deliv.get("delivery_pct"),
                "avg_20d_delivery_pct": deliv.get("avg_20d_delivery_pct"),
                "delivery_signal": deliv.get("delivery_signal"),
            }
        )

    pe_vals = [_to_dec(r["pe_ratio"]) for r in rows]
    valid_pes = [p for p in pe_vals if p is not None and p > ZERO]
    median_pe = decimal_median(valid_pes)

    for r in rows:
        p_dec = _to_dec(r["pe_ratio"])
        prem = compute_pe_vs_median_pct(p_dec, median_pe)
        r["pe_vs_median_pct"] = str(prem) if prem is not None else None
        r["composite_score"] = str(_score_peer_row(r, median_pe))

    ranked = sorted(
        rows,
        key=lambda r: (-Decimal(r["composite_score"]), r["symbol"]),
    )
    target_rank = 1
    target_row = rows[0] if rows else {}
    for idx, r in enumerate(ranked, 1):
        r["peer_rank"] = idx
        if r["symbol"] == sym:
            target_rank = idx
            target_row = r

    target_pe_disc = _to_dec(target_row.get("pe_vs_median_pct"))
    summary = _build_relative_edge_summary(
        sym, group_name, target_rank, len(ranked), target_pe_disc, target_row
    )

    result: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbol": sym,
        "peer_group": group_name,
        "peer_count": len(ranked),
        "target_rank": target_rank,
        "peer_rank_label": f"#{target_rank} of {len(ranked)}",
        "peer_median_pe": str(median_pe) if median_pe is not None else None,
        "target_pe_vs_median_pct": str(target_pe_disc) if target_pe_disc is not None else None,
        "relative_edge_summary": summary,
        "peers": ranked,
    }

    if rclient is not None and allow_network:
        try:
            rclient.setex(cache_key, CACHE_TTL_SECONDS, json.dumps(result, default=str))
        except Exception:
            pass
    return result
