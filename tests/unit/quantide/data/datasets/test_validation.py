"""L1 contract checks: columns, keys, status semantics and numeric domains."""

from __future__ import annotations

import datetime as dt
from typing import cast

import polars as pl
import pytest

from quantide.data.datasets.errors import SchemaMismatchError
from quantide.data.datasets.schema import empty_frame
from quantide.data.datasets.validation import validate_frame

DAY = dt.date(2024, 5, 15)


def _bars(**overrides) -> pl.DataFrame:
    row = {
        "date": DAY,
        "asset": "600519.SH",
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 12_345.0,
        "amount": 98_765.4,
        "price_status": "ok",
    }
    row.update(overrides)
    return pl.DataFrame([row])


def test_valid_bar_has_no_violations():
    assert validate_frame("bars:1d", _bars()) == []


def test_missing_standard_column_is_reported():
    frame = _bars().drop("volume")
    fields = {item.field for item in validate_frame("bars:1d", frame)}
    assert "volume" in fields


def test_wrong_dtype_is_reported():
    frame = _bars().with_columns(pl.col("close").cast(pl.Utf8))
    fields = {item.field for item in validate_frame("bars:1d", frame)}
    assert "close" in fields


def test_duplicate_primary_key_is_reported():
    frame = pl.concat([_bars(), _bars()])
    messages = [item.message for item in validate_frame("bars:1d", frame)]
    assert any("重复" in message for message in messages)


def test_illegal_status_value_is_reported():
    frame = _bars(price_status="mystery")
    messages = [item.message for item in validate_frame("bars:1d", frame)]
    assert any("非法取值" in message for message in messages)


def test_null_status_is_reported():
    frame = _bars(price_status=None)
    fields = {item.field for item in validate_frame("bars:1d", frame)}
    assert "price_status" in fields


def test_ok_status_requires_values():
    frame = _bars(close=None)
    messages = [item.message for item in validate_frame("bars:1d", frame)]
    assert any("空数值" in message for message in messages)


@pytest.mark.parametrize("status", ["unpublished", "no_permission", "not_applicable"])
def test_unknown_status_requires_null_values(status):
    frame = pl.DataFrame(
        {
            "date": [DAY],
            "asset": ["600519.SH"],
            "up_limit": [None],
            "down_limit": [None],
            "status": [status],
        }
    )
    assert validate_frame("limit_price", frame) == []


@pytest.mark.parametrize("status", ["unpublished", "no_permission", "not_applicable"])
def test_unknown_status_with_values_is_rejected(status):
    frame = pl.DataFrame(
        {
            "date": [DAY],
            "asset": ["600519.SH"],
            "up_limit": [10.0],
            "down_limit": [9.0],
            "status": [status],
        }
    )
    messages = [item.message for item in validate_frame("limit_price", frame)]
    assert any("仍有数值" in message for message in messages)


def test_negative_price_is_reported():
    frame = _bars(open=-1.0)
    fields = {item.field for item in validate_frame("bars:1d", frame)}
    assert "open" in fields


def test_negative_volume_is_reported():
    frame = _bars(volume=-5.0)
    fields = {item.field for item in validate_frame("bars:1d", frame)}
    assert "volume" in fields


def test_extra_columns_are_allowed():
    frame = _bars().with_columns(pl.lit("tushare").alias("source"))
    assert validate_frame("bars:1d", frame) == []


def test_optional_columns_may_be_absent():
    frame = pl.DataFrame(
        {
            "date": [DAY],
            "asset": ["600519.SH"],
            "is_st": [False],
            "status": ["ok"],
        }
    )
    assert validate_frame("st_status", frame) == []


def test_non_dataframe_is_rejected():
    with pytest.raises(SchemaMismatchError):
        validate_frame("bars:1d", cast(pl.DataFrame, "not a frame"))


def test_empty_frame_with_standard_columns_is_valid():
    for dataset in ("calendar", "security_list", "bars:1d", "st_status", "limit_price"):
        assert validate_frame(dataset, empty_frame(dataset)) == []
