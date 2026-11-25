"""Local monthly signature: 800 real warm-up sessions plus closed-month calendar."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.service.local_market_snapshot import (
    LocalMarketIncomplete,
    materialized_month_ends,
    read_local_store_market,
    read_materialized_market,
    write_local_market,
)
from tests.e2e.support.monthly_seed import MONTHLY_ASSET, seed_monthly_market

START = dt.date(2024, 5, 1)
END = dt.date(2024, 11, 15)
WARMUP = 800


@pytest.fixture
def market(tmp_path: Path) -> Path:
    return seed_monthly_market(tmp_path / "market")


def _read(home: Path):
    return read_local_store_market(
        home,
        assets=[MONTHLY_ASSET],
        start=START,
        end=END,
        warmup_sessions=WARMUP,
        interval="1M",
    )


def test_monthly_signature_binds_daily_history_calendar_and_auxiliary_rows(market, tmp_path):
    frames = _read(market)
    tables = {table.name: table for table in frames.snapshot.tables}

    assert frames.snapshot.interval == "1M"
    assert frames.snapshot.schema == "local-monthly-v1"
    assert frames.snapshot.digest.startswith("local-monthly:")
    assert frames.snapshot.warmup_sessions == WARMUP
    assert frames.snapshot.history_start < START
    assert frames.snapshot.assets == (MONTHLY_ASSET,)
    assert frames.minute is None
    assert tables["bars:1d"].present is True
    assert tables["calendar"].present is True
    assert "2024-12-02" in [value.isoformat() for value in frames.calendar["date"]]

    directory = write_local_market(frames, tmp_path / "materialized")
    restored = read_materialized_market(directory)

    assert restored.snapshot.digest == frames.snapshot.digest
    assert restored.snapshot.interval == "1M"
    assert restored.daily.equals(frames.daily)
    assert materialized_month_ends(directory, START, END) == (
        dt.date(2024, 5, 31),
        dt.date(2024, 6, 28),
        dt.date(2024, 7, 31),
        dt.date(2024, 8, 30),
        dt.date(2024, 9, 30),
        dt.date(2024, 10, 31),
    )


def test_monthly_digest_changes_when_the_next_session_calendar_changes(market):
    before = _read(market).snapshot
    path = market / "data/calendar.parquet"
    calendar = pl.read_parquet(path).with_columns(
        pl.when(pl.col("date") == dt.date(2024, 12, 2))
        .then(0)
        .otherwise(pl.col("is_open"))
        .alias("is_open")
    )
    calendar.write_parquet(path)

    after = _read(market).snapshot

    assert after.digest != before.digest
    assert after.digest.startswith("local-monthly:")


def test_monthly_signature_refuses_a_calendar_without_the_next_session(market):
    path = market / "data/calendar.parquet"
    calendar = pl.read_parquet(path).filter(pl.col("date") <= dt.date(2024, 11, 29))
    calendar.write_parquet(path)

    with pytest.raises(LocalMarketIncomplete, match="缺少下月首个交易日"):
        _read(market)


def test_monthly_signature_refuses_a_missing_warmup_bar(market):
    path = market / "data/bars/daily/partition_key_year=2023/partition_key_month=12/part-0.parquet"
    frame = pl.read_parquet(path)
    missing_day = frame.filter(pl.col("asset") == MONTHLY_ASSET)["date"].max()
    frame = frame.filter(
        ~((pl.col("asset") == MONTHLY_ASSET) & (pl.col("date") == missing_day))
    )
    frame.write_parquet(path)

    with pytest.raises(LocalMarketIncomplete, match="缺少 1 个交易日行情"):
        _read(market)
