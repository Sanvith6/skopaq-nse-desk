"""Unit tests for official NSE daily Delivery % microstructure tracker."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from extensions.delivery_tracker import classify_delivery_signal, parse_bhavdata_csv

SAMPLE_BHAV_CSV = "\n".join(
    [
        "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE,"
        " LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS,"
        " NO_OF_TRADES, DELIV_QTY, DELIV_PER",
        " RELIANCE , EQ , 01-Jan-2027 , 1200.00 , 1205.00 , 1220.00 , 1200.00 ,"
        " 1218.00 , 1218.00 , 1212.50 , 1000000 , 12125.00 , 50000 , 620000 , 62.00 ",
        " TCS , BE , 01-Jan-2027 , 2500.00 , 2500.00 , 2510.00 , 2490.00 ,"
        " 2506.00 , 2506.00 , 2502.00 , 500000 , 12510.00 , 30000 , 300000 , 60.00 ",
        " NOTIN50 , EQ , 01-Jan-2027 , 100.00 , 100.00 , 102.00 , 99.00 ,"
        " 101.00 , 101.00 , 100.50 , 10000 , 10.05 , 200 , 5000 , 50.00 ",
        " TCS , EQ , 01-Jan-2027 , 2500.00 , 2502.00 , 2515.00 , 2495.00 ,"
        " 2506.00 , 2506.00 , 2505.00 , 800000 , 20040.00 , 40000 , 480000 , 60.00 ",
    ]
)


def test_parse_bhavdata_csv_trims_whitespace_and_filters_series_and_universe() -> None:
    rows = parse_bhavdata_csv(SAMPLE_BHAV_CSV, date(2027, 1, 1))
    assert len(rows) == 2
    by_sym = {r["symbol"]: r for r in rows}
    assert set(by_sym.keys()) == {"RELIANCE", "TCS"}

    rel = by_sym["RELIANCE"]
    assert isinstance(rel["close_price"], Decimal)
    assert rel["close_price"] == Decimal("1218.00")
    assert rel["day_return_pct"] == Decimal("1.50")
    assert rel["traded_qty"] == 1000000
    assert rel["deliverable_qty"] == 620000
    assert rel["delivery_pct"] == Decimal("62.00")

    tcs = by_sym["TCS"]
    assert tcs["traded_qty"] == 800000  # BE series skipped, only EQ kept


def test_parse_bhavdata_csv_rejects_date1_mismatch() -> None:
    with pytest.raises(ValueError, match="DATE1 mismatch"):
        parse_bhavdata_csv(SAMPLE_BHAV_CSV, date(2026, 12, 31))


def test_classify_delivery_signal_decimal_thresholds() -> None:
    assert (
        classify_delivery_signal(
            day_return_pct=Decimal("1.20"),
            delivery_pct=Decimal("60.00"),
            avg_20d_delivery_pct=Decimal("50.00"),
        )
        == "ACCUMULATION"
    )
    assert (
        classify_delivery_signal(
            day_return_pct=Decimal("-1.20"),
            delivery_pct=Decimal("60.00"),
            avg_20d_delivery_pct=Decimal("50.00"),
        )
        == "DISTRIBUTION"
    )
    assert (
        classify_delivery_signal(
            day_return_pct=Decimal("2.50"),
            delivery_pct=Decimal("30.00"),
            avg_20d_delivery_pct=Decimal("50.00"),
        )
        == "INTRADAY_CHURN"
    )
    assert (
        classify_delivery_signal(
            day_return_pct=Decimal("0.20"),
            delivery_pct=Decimal("52.00"),
            avg_20d_delivery_pct=Decimal("50.00"),
        )
        == "NORMAL"
    )
    assert (
        classify_delivery_signal(
            day_return_pct=Decimal("1.00"),
            delivery_pct=None,
            avg_20d_delivery_pct=Decimal("50.00"),
        )
        == "NO_DELIVERY_DATA"
    )
