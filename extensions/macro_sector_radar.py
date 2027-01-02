"""10-Sector NSE Rotation Quadrant & India Macro Radar (strictly Decimal).

Tracks 10 NSE Sectoral Indices + 4 core India macro drivers using completed EOD bars
(strictly respecting the 16:00 IST cutoff) cached in `data/historical/` + Redis (6h).
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import redis

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extensions.backtest_wfa import most_recent_completed_nse_day  # noqa: E402

HISTORICAL_DIR = REPO_ROOT / "data" / "historical"
DEFAULT_REDIS_URL = "redis://localhost:6380/0"
CACHE_KEY = "skopaq:macro_sector_radar:v1"
CACHE_TTL_SECONDS = 21600  # 6 hours

TWO_DP = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

SECTOR_INDICES: dict[str, str] = {
    "NIFTY BANK": "^NSEBANK",
    "NIFTY IT": "^CNXIT",
    "NIFTY PHARMA": "^CNXPHARMA",
    "NIFTY AUTO": "^CNXAUTO",
    "NIFTY FMCG": "^CNXFMCG",
    "NIFTY METAL": "^CNXMETAL",
    "NIFTY ENERGY": "^CNXENERGY",
    "NIFTY REALTY": "^CNXREALTY",
    "NIFTY PSU BANK": "^CNXPSUBANK",
    "NIFTY INFRA": "^CNXINFRA",
}

SECTOR_ALIAS_TO_INDEX: dict[str, str] = {
    "BANKING": "NIFTY BANK",
    "IT": "NIFTY IT",
    "PHARMA": "NIFTY PHARMA",
    "AUTO": "NIFTY AUTO",
    "FMCG": "NIFTY FMCG",
    "METALS": "NIFTY METAL",
    "ENERGY": "NIFTY ENERGY",
    "REALTY": "NIFTY REALTY",
    "PSU_BANKS": "NIFTY PSU BANK",
    "INFRA": "NIFTY INFRA",
    "DEFENCE": "NIFTY INFRA",
    "NBFC": "NIFTY BANK",
    "INSURANCE": "NIFTY BANK",
}

MACRO_DRIVERS: dict[str, str] = {
    "USD/INR": "INR=X",
    "Brent Crude": "BZ=F",
    "US 10Y Yield": "^TNX",
    "Gold": "GC=F",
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


def classify_rotation_quadrant(
    rs_1m_pct: Optional[Decimal],
    rs_3m_pct: Optional[Decimal],
) -> str:
    """Institutional Relative Rotation quadrant from 1M (21d) & 3M (63d) RS vs ^NSEI."""
    if rs_1m_pct is None or rs_3m_pct is None:
        return "UNKNOWN"
    if rs_3m_pct > ZERO and rs_1m_pct > ZERO:
        return "LEADING"
    if rs_3m_pct <= ZERO and rs_1m_pct > ZERO:
        return "IMPROVING"
    if rs_3m_pct > ZERO and rs_1m_pct <= ZERO:
        return "WEAKENING"
    return "LAGGING"


def tag_macro_impact(name: str, chg_21d_pct: Optional[Decimal]) -> tuple[str, str]:
    """Deterministic India sector-impact label & explanation from 21d macro move."""
    if chg_21d_pct is None:
        return "NO_DATA", "Insufficient completed-session history."
    if name == "USD/INR":
        if chg_21d_pct >= Decimal("0.75"):
            return "EXPORTER_TAILWIND", "Rising USD/INR helps IT/Pharma; pressures importers."
        if chg_21d_pct <= Decimal("-0.75"):
            return "RUPEE_STRENGTH", "Stronger INR eases import costs; mild drag on IT/Pharma."
        return "NEUTRAL", "FX range-bound."
    if name == "Brent Crude":
        if chg_21d_pct <= Decimal("-3.00"):
            return "DOMESTIC_TAILWIND", "Falling Brent aids Auto, Paints, Tyres, and OMCs."
        if chg_21d_pct >= Decimal("3.00"):
            return "MARGIN_HEADWIND", "Rising Brent pressures Auto, Paints, Tyres, and CAD."
        return "NEUTRAL", "Crude oil range-bound."
    if name == "US 10Y Yield":
        if chg_21d_pct >= Decimal("4.00"):
            return "FII_HEADWIND", "Rising US 10Y pressures EM/FII flows & growth multiples."
        if chg_21d_pct <= Decimal("-4.00"):
            return "FII_TAILWIND", "Easing US 10Y supports EM inflows & rate-sensitives."
        return "NEUTRAL", "US yields stable."
    if name == "Gold":
        if chg_21d_pct >= Decimal("3.00"):
            return "RISK_OFF_HEDGE", "Gold bid signals defensive/inflation-hedge demand."
        if chg_21d_pct <= Decimal("-3.00"):
            return "RISK_ON", "Softening gold aligns with higher risk appetite."
        return "NEUTRAL", "Gold range-bound."
    return "NEUTRAL", "Tracked macro series."


def _pct_change(series: list[Decimal], lookback: int) -> Optional[Decimal]:
    if len(series) <= lookback:
        return None
    old = series[-(lookback + 1)]
    now = series[-1]
    if old <= ZERO:
        return None
    return _q2(((now - old) / old) * HUNDRED)


def _fetch_completed_closes(ticker: str, cache_name: str, *, allow_network: bool = True) -> list[Decimal]:  # noqa: E501
    import pandas as pd

    HISTORICAL_DIR.mkdir(parents=True, exist_ok=True)
    safe = cache_name.replace("^", "").replace("=", "_").replace(" ", "_")
    path = HISTORICAL_DIR / f"radar_{safe}.csv"
    last_done = most_recent_completed_nse_day()

    df: Any = None
    if path.exists():
        try:
            cached = pd.read_csv(path, index_col=0, parse_dates=True)
            if not cached.empty:
                last_dt = cached.index[-1].date()
                if last_dt >= last_done or not allow_network:
                    df = cached
        except Exception:
            df = None

    if df is None and allow_network:
        try:
            import yfinance as yf

            start = (last_done - timedelta(days=150)).isoformat()
            end = (last_done + timedelta(days=1)).isoformat()
            dl = yf.download(
                ticker,
                start=start,
                end=end,
                auto_adjust=True,
                progress=False,
                threads=False,
            )
            if dl is not None and not dl.empty:
                if isinstance(dl.columns, pd.MultiIndex):
                    dl.columns = dl.columns.get_level_values(0)
                dl = dl[dl["Close"].notna() & (dl["Close"] > 0)]
                dl = dl[[idx.date() <= last_done for idx in dl.index]]
                if not dl.empty:
                    dl.to_csv(path)
                    df = dl
        except Exception:
            df = None

    if df is None or getattr(df, "empty", True):
        return []
    out: list[Decimal] = []
    for v in df["Close"].tolist():
        d = _to_dec(v)
        if d is not None and d > ZERO:
            out.append(_q2(d))
    return out


def _excess(sec_ret: Optional[Decimal], bench_ret: Optional[Decimal]) -> Optional[Decimal]:
    if sec_ret is None or bench_ret is None:
        return None
    return _q2(sec_ret - bench_ret)


def build_macro_sector_radar(
    *,
    use_cache: bool = True,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Build 10-sector rotation quadrant matrix + 4 India macro drivers."""
    rclient: Optional[redis.Redis] = None
    try:
        rclient = redis.from_url(
            os.environ.get("REDIS_URL", DEFAULT_REDIS_URL),
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        if use_cache:
            cached = rclient.get(CACHE_KEY)
            if cached:
                return json.loads(cached)
    except Exception:
        rclient = None

    nsei_closes = _fetch_completed_closes("^NSEI", "NSEI", allow_network=allow_network)
    b_1w = _pct_change(nsei_closes, 5)
    b_1m = _pct_change(nsei_closes, 21)
    b_3m = _pct_change(nsei_closes, 63)

    sectors: list[dict[str, Any]] = []
    for name, ticker in SECTOR_INDICES.items():
        closes = _fetch_completed_closes(ticker, ticker, allow_network=allow_network)
        r_1w = _excess(_pct_change(closes, 5), b_1w)
        r_1m = _excess(_pct_change(closes, 21), b_1m)
        r_3m = _excess(_pct_change(closes, 63), b_3m)
        quad = classify_rotation_quadrant(r_1m, r_3m)
        sectors.append(
            {
                "sector": name,
                "ticker": ticker,
                "last_close": str(closes[-1]) if closes else None,
                "rs_1w_pct": str(r_1w) if r_1w is not None else None,
                "rs_1m_pct": str(r_1m) if r_1m is not None else None,
                "rs_3m_pct": str(r_3m) if r_3m is not None else None,
                "quadrant": quad,
            }
        )

    ranked_sectors = sorted(
        sectors,
        key=lambda s: (
            -(_to_dec(s["rs_3m_pct"]) or Decimal("-999")),
            -(_to_dec(s["rs_1m_pct"]) or Decimal("-999")),
            s["sector"],
        ),
    )
    leaders = [
        s for s in ranked_sectors if s["quadrant"] in ("LEADING", "IMPROVING")
    ][:3]
    laggards = [s for s in reversed(ranked_sectors) if s["quadrant"] == "LAGGING"][:3]

    macros: list[dict[str, Any]] = []
    for name, ticker in MACRO_DRIVERS.items():
        closes = _fetch_completed_closes(ticker, ticker, allow_network=allow_network)
        c_5d = _pct_change(closes, 5)
        c_21d = _pct_change(closes, 21)
        impact, note = tag_macro_impact(name, c_21d)
        macros.append(
            {
                "driver": name,
                "ticker": ticker,
                "last_close": str(closes[-1]) if closes else None,
                "chg_5d_pct": str(c_5d) if c_5d is not None else None,
                "chg_21d_pct": str(c_21d) if c_21d is not None else None,
                "impact_tag": impact,
                "note": note,
            }
        )

    result: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of_date": most_recent_completed_nse_day().isoformat(),
        "benchmark": {
            "ticker": "^NSEI",
            "ret_1w_pct": str(b_1w) if b_1w is not None else None,
            "ret_1m_pct": str(b_1m) if b_1m is not None else None,
            "ret_3m_pct": str(b_3m) if b_3m is not None else None,
        },
        "sectors": ranked_sectors,
        "top_leaders": leaders,
        "bottom_laggards": laggards,
        "macro_drivers": macros,
    }

    if rclient is not None and allow_network:
        try:
            rclient.setex(CACHE_KEY, CACHE_TTL_SECONDS, json.dumps(result, default=str))
        except Exception:
            pass
    return result


def get_sector_quadrant_for_sector(
    sector_label: str,
    radar: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Look up the NSE sectoral index rotation quadrant for a company's sector."""
    idx_name = SECTOR_ALIAS_TO_INDEX.get((sector_label or "").upper())
    if not idx_name:
        return {"index": None, "quadrant": "UNKNOWN", "rs_1m_pct": None, "rs_3m_pct": None}
    data = radar if radar is not None else build_macro_sector_radar(use_cache=True)
    for row in data.get("sectors", []):
        if row.get("sector") == idx_name:
            return {
                "index": idx_name,
                "quadrant": row.get("quadrant", "UNKNOWN"),
                "rs_1m_pct": row.get("rs_1m_pct"),
                "rs_3m_pct": row.get("rs_3m_pct"),
            }
    return {"index": idx_name, "quadrant": "UNKNOWN", "rs_1m_pct": None, "rs_3m_pct": None}


def main() -> int:
    radar = build_macro_sector_radar(use_cache=False)
    print(
        f"=== 10-SECTOR ROTATION RADAR (as of {radar['as_of_date']}, "
        f"^NSEI 1M={radar['benchmark']['ret_1m_pct']}% 3M={radar['benchmark']['ret_3m_pct']}%) ==="
    )
    print(f"{'Sector':<16} {'1W RS%':>8} {'1M RS%':>8} {'3M RS%':>8}  {'Quadrant':<10}")
    print("-" * 58)
    for s in radar["sectors"]:
        print(
            f"{s['sector']:<16} {str(s['rs_1w_pct']):>8} {str(s['rs_1m_pct']):>8} "
            f"{str(s['rs_3m_pct']):>8}  {s['quadrant']:<10}"
        )
    print("\n=== INDIA MACRO DRIVERS ===")
    for m in radar["macro_drivers"]:
        print(
            f"  {m['driver']:<14} last={str(m['last_close']):>9}  "
            f"5d={str(m['chg_5d_pct']):>7}%  21d={str(m['chg_21d_pct']):>7}%  [{m['impact_tag']}]"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
