"""Aux partition writes, upsert semantics and the status-aware merge rule."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.data.datasets.store import (
    aux_root,
    aux_shadowed,
    daily_columns_for,
    merge_aux,
    read_aux,
    write_aux,
)

DAY = dt.date(2024, 5, 15)


def _st(date: dt.date = DAY, asset: str = "600519.SH", value: bool = True) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [date],
            "asset": [asset],
            "is_st": [value],
            "status": ["ok"],
            "reason": [None],
            "effective_date": [None],
        }
    )


def _daily(date: dt.date = DAY, status: str = "unpublished", is_st=None, **overrides) -> pl.DataFrame:
    row = {
        "date": date,
        "asset": "600519.SH",
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 1000.0,
        "amount": 100_000.0,
        "price_status": "ok",
        "is_st": is_st,
        "st_status": status,
    }
    row.update(overrides)
    return pl.DataFrame([row])


def test_write_aux_partitions_by_year_and_month(tmp_path):
    write_aux("st_status", _st(), tmp_path)
    target = (
        aux_root("st_status", tmp_path)
        / "partition_key_year=2024"
        / "partition_key_month=05"
        / "part-0.parquet"
    )
    assert target.exists()


def test_write_aux_replaces_same_key(tmp_path):
    write_aux("st_status", _st(value=True), tmp_path)
    write_aux("st_status", _st(value=False), tmp_path)
    frame = read_aux("st_status", tmp_path)
    assert frame.height == 1
    assert frame["is_st"].to_list() == [False]


def test_write_aux_keeps_other_keys(tmp_path):
    write_aux("st_status", _st(asset="600519.SH"), tmp_path)
    write_aux("st_status", _st(asset="000001.SZ"), tmp_path)
    assert read_aux("st_status", tmp_path).height == 2


def test_read_aux_bounds_by_date(tmp_path):
    write_aux("st_status", _st(dt.date(2024, 5, 15)), tmp_path)
    write_aux("st_status", _st(dt.date(2024, 6, 17)), tmp_path)
    assert read_aux("st_status", tmp_path, start=dt.date(2024, 6, 1)).height == 1


def test_read_aux_missing_root_is_typed_empty(tmp_path):
    frame = read_aux("st_status", tmp_path)
    assert frame.height == 0
    assert "status" in frame.columns


def test_aux_root_rejects_daily_only_dataset(tmp_path):
    with pytest.raises(ValueError):
        aux_root("bars:1d", tmp_path)


def test_merge_daily_ok_wins(tmp_path):
    daily = _daily(status="ok", is_st=False)
    merged = merge_aux(daily, _st(value=True), dataset="st_status")
    assert merged["is_st"].to_list() == [False]


def test_merge_daily_unpublished_yields_to_aux():
    daily = _daily(status="unpublished", is_st=None)
    merged = merge_aux(daily, _st(value=True), dataset="st_status")
    assert merged["is_st"].to_list() == [True]
    assert merged["st_status"].to_list() == ["ok"]


def test_merge_daily_no_permission_is_never_overwritten():
    daily = _daily(status="no_permission", is_st=None)
    merged = merge_aux(daily, _st(value=True), dataset="st_status")
    assert merged["is_st"].to_list() == [None]
    assert merged["st_status"].to_list() == ["no_permission"]


def test_merge_daily_not_applicable_is_never_overwritten():
    daily = _daily(status="not_applicable", is_st=None)
    merged = merge_aux(daily, _st(value=True), dataset="st_status")
    assert merged["st_status"].to_list() == ["not_applicable"]


def test_merge_without_aux_leaves_daily_untouched():
    daily = _daily(status="unpublished", is_st=None)
    empty = pl.DataFrame()
    merged = merge_aux(daily, empty, dataset="st_status")
    assert merged["st_status"].to_list() == ["unpublished"]


def test_merge_requires_status_column_and_adds_it():
    daily = _daily().drop("st_status")
    merged = merge_aux(daily, _st(value=True), dataset="st_status")
    assert "st_status" in merged.columns


def test_limit_price_projection_uses_limit_status():
    aux = pl.DataFrame(
        {
            "date": [DAY],
            "asset": ["600519.SH"],
            "up_limit": [11.0],
            "down_limit": [9.0],
            "status": ["ok"],
        }
    )
    projection = daily_columns_for("limit_price", aux)
    assert "limit_status" in projection.columns
    assert "up_limit" in projection.columns


def test_aux_shadowed_counts_redundant_writes():
    daily = _daily(status="ok", is_st=False)
    assert aux_shadowed(daily, _st(value=True), "st_status") == 1
    assert aux_shadowed(_daily(status="unpublished"), _st(value=True), "st_status") == 0


def test_aux_shadowed_empty_sides_are_zero():
    assert aux_shadowed(pl.DataFrame(), _st(), "st_status") == 0
    assert aux_shadowed(_daily(), pl.DataFrame(), "st_status") == 0
