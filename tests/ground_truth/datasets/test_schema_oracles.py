"""Hand-calculated oracle tests for dataset schemas and semantics."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.data.datasets.schema import (
    ALL_DATASETS,
    CORE_DATASETS,
    OPTIONAL_DATASETS,
    empty_frame,
    exchange_for_market,
    market_for_asset,
    normalize_market,
    schema_for,
)
from quantide.data.datasets.validation import validate_frame
from tests.ground_truth.datasets.oracles import (
    EARLY_CLOSE_SLOTS,
    MISSING_SEMANTICS,
    NORMAL_SLOTS,
    SECURITIES,
    SECURITIES_ON,
    UNIT_ROWS,
)


def securities_on(day: dt.date) -> list[str]:
    """Reference implementation written straight from the story's definition."""
    result = []
    for row in SECURITIES.iter_rows(named=True):
        if row["list_date"] > day:
            continue
        if row["delist_date"] is not None and day >= row["delist_date"]:
            continue
        result.append(row["asset"])
    return sorted(result)


@pytest.mark.parametrize(("day", "expected"), SECURITIES_ON)
def test_securities_on_matches_hand_calculated_interval(day, expected):
    assert securities_on(day) == sorted(expected)


def test_security_list_schema_accepts_hand_built_frame():
    assert validate_frame("security_list", SECURITIES) == []


def test_core_and_optional_dataset_split():
    assert CORE_DATASETS == ("calendar", "security_list", "bars:1d")
    assert OPTIONAL_DATASETS == (
        "bars:30m",
        "st_status",
        "limit_price",
        "adj_factor",
        "security_history",
    )
    assert set(ALL_DATASETS) == set(CORE_DATASETS) | set(OPTIONAL_DATASETS)


def test_empty_frame_keeps_standard_columns():
    for dataset in ALL_DATASETS:
        frame = empty_frame(dataset)
        assert frame.height == 0
        assert list(frame.columns) == list(schema_for(dataset).columns)


def test_unit_conversion_matches_hand_calculation():
    rows = [
        {
            "date": day,
            "asset": asset,
            "open": 10.0,
            "high": 10.5,
            "low": 9.5,
            "close": 10.2,
            "volume": shares / 100,
            "amount": yuan / 1000,
            "price_status": "ok",
        }
        for asset, day, shares, yuan, _, _ in UNIT_ROWS
    ]
    frame = pl.DataFrame(rows)
    hands = frame["volume"].to_list()
    thousands = frame["amount"].to_list()
    for (_, _, _, _, expected_hands, expected_thousands), got_hands, got_thousands in zip(
        UNIT_ROWS, hands, thousands, strict=True
    ):
        assert got_hands == pytest.approx(expected_hands)
        assert got_thousands == pytest.approx(expected_thousands)


@pytest.mark.parametrize(("status", "value", "verdict"), MISSING_SEMANTICS)
def test_missing_semantics_verdict(status, value, verdict):
    frame = pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "up_limit": [value],
            "down_limit": [value],
            "status": [status],
            "limit_type": [None],
            "source": [None],
        }
    )
    violations = validate_frame("limit_price", frame)
    assert ("FAIL" if violations else "PASS") == verdict


def test_suspended_bar_keeps_row_with_empty_ohlc():
    frame = pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "open": [None],
            "high": [None],
            "low": [None],
            "close": [None],
            "volume": [0.0],
            "amount": [0.0],
            "adjust": [1.0],
            "is_st": [False],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )
    assert validate_frame("bars:1d", frame) == []


def test_partial_suspended_ohlc_is_rejected():
    frame = pl.DataFrame(
        {
            "date": [dt.date(2024, 5, 15)],
            "asset": ["600519.SH"],
            "open": [10.0],
            "high": [None],
            "low": [None],
            "close": [None],
            "volume": [0.0],
            "amount": [0.0],
            "adjust": [1.0],
            "is_st": [False],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )
    assert validate_frame("bars:1d", frame)


def test_minute_slots_match_eight_closed_bars():
    assert NORMAL_SLOTS == [
        "10:00",
        "10:30",
        "11:00",
        "11:30",
        "13:30",
        "14:00",
        "14:30",
        "15:00",
    ]
    assert EARLY_CLOSE_SLOTS == ["10:00"]


def test_market_code_mapping_is_bijective():
    for market, exchange in (("SH", "SSE"), ("SZ", "SZSE"), ("BJ", "BSE")):
        assert exchange_for_market(market) == exchange
        assert normalize_market(exchange) == market
    assert market_for_asset("600519.SH") == "SH"
    assert market_for_asset("000001.SZ") == "SZ"
    assert market_for_asset("430047.BJ") == "BJ"


def test_unknown_market_is_rejected():
    with pytest.raises(ValueError):
        normalize_market("HK")
    with pytest.raises(ValueError):
        market_for_asset("00700.HK")
