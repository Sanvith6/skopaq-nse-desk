"""Canonical NSE universe presets & sector map (exact 50 NIFTY constituents)."""

from __future__ import annotations

WATCHLIST5_SYMBOLS: list[str] = [
    "RELIANCE",
    "TCS",
    "INFY",
    "HDFCBANK",
    "ICICIBANK",
]

NIFTY15_SYMBOLS: list[str] = [
    "RELIANCE", "ONGC", "NTPC",         # ENERGY
    "TCS", "INFY", "HCLTECH",           # IT
    "HDFCBANK", "ICICIBANK", "SBIN",    # BANKING
    "MARUTI", "M&M",                    # AUTO
    "SUNPHARMA", "CIPLA",               # PHARMA
    "ITC", "LT",                        # FMCG / INFRA
]

# Exact 50-symbol NIFTY 50 universe mapped to canonical RiskCage sectors.
NIFTY50_SECTOR_MAP: dict[str, str] = {
    # BANKING (6)
    "HDFCBANK": "BANKING",
    "ICICIBANK": "BANKING",
    "SBIN": "BANKING",
    "KOTAKBANK": "BANKING",
    "AXISBANK": "BANKING",
    "INDUSINDBK": "BANKING",
    # NBFC (3)
    "BAJFINANCE": "NBFC",
    "BAJAJFINSV": "NBFC",
    "SHRIRAMFIN": "NBFC",
    # INSURANCE (2)
    "HDFCLIFE": "INSURANCE",
    "SBILIFE": "INSURANCE",
    # IT (6)
    "TCS": "IT",
    "INFY": "IT",
    "HCLTECH": "IT",
    "WIPRO": "IT",
    "TECHM": "IT",
    "LTIM": "IT",
    # ENERGY (5)
    "RELIANCE": "ENERGY",
    "ONGC": "ENERGY",
    "NTPC": "ENERGY",
    "POWERGRID": "ENERGY",
    "COALINDIA": "ENERGY",
    # AUTO (5)
    "MARUTI": "AUTO",
    "TATAMOTORS": "AUTO",
    "M&M": "AUTO",
    "BAJAJ-AUTO": "AUTO",
    "EICHERMOT": "AUTO",
    # PHARMA (5)
    "SUNPHARMA": "PHARMA",
    "DRREDDY": "PHARMA",
    "CIPLA": "PHARMA",
    "DIVISLAB": "PHARMA",
    "APOLLOHOSP": "PHARMA",
    # FMCG (5)
    "ITC": "FMCG",
    "HINDUNILVR": "FMCG",
    "NESTLEIND": "FMCG",
    "BRITANNIA": "FMCG",
    "TATACONSUM": "FMCG",
    # CONSUMER (2)
    "TITAN": "CONSUMER",
    "TRENT": "CONSUMER",
    # CHEMICALS (1)
    "ASIANPAINT": "CHEMICALS",
    # METALS (3)
    "TATASTEEL": "METALS",
    "JSWSTEEL": "METALS",
    "HINDALCO": "METALS",
    # CEMENT (2)
    "ULTRACEMCO": "CEMENT",
    "GRASIM": "CEMENT",
    # INFRA (3)
    "LT": "INFRA",
    "ADANIPORTS": "INFRA",
    "ADANIENT": "INFRA",
    # TELECOM (1)
    "BHARTIARTL": "TELECOM",
    # DEFENCE (1)
    "BEL": "DEFENCE",
}

NIFTY50_SYMBOLS: list[str] = list(NIFTY50_SECTOR_MAP.keys())

UNIVERSES: dict[str, list[str]] = {
    "watchlist": WATCHLIST5_SYMBOLS,
    "watchlist5": WATCHLIST5_SYMBOLS,
    "nifty15": NIFTY15_SYMBOLS,
    "nifty50": NIFTY50_SYMBOLS,
}
