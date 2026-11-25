"""Local 30m snapshot: signed closed bars, slot coverage and fail-closed refusals.

The 30m gate may only ever authorise a replay on the exact closed minute bars it
signed.  These tests build an offline market from the committed daily fixture
plus a deterministic eight-slot 30m generator, so every assertion is traceable
and no network or random data is involved.
"""

from __future__ import annotations

import datetime as dt
import shutil
from pathlib import Path

import polars as pl
import pytest

from quantide.service.local_market_snapshot import (
    LocalMarketIncomplete,
    is_local_digest,
    materialized_slots,
    read_local_store_market,
    read_materialized_market,
    write_local_market,
)
from quantide.service.local_minute_snapshot import (
    MINUTE_SLOT_TIMES,
    read_local_store_minute_market,
    sign_local_minute,
)
from tests.e2e.support.market_seed import ASSETS_ROOT, seed_market_data
from tests.e2e.support.minute_seed import minute_bars_from_daily, seed_minute30

ASSET = "000001.SZ"
SESSIONS = tuple(dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8, 9, 10))
START, END = SESSIONS[0], SESSIONS[-1]
MINUTE_PART = Path(
    "data/bars/minute30/partition_key_year=2024/partition_key_month=01/part-0.parquet"
)


def _minute_frame() -> pl.DataFrame:
    daily = pl.read_parquet(ASSETS_ROOT / "2024_bars.parquet")
    return minute_bars_from_daily(daily, assets=[ASSET], sessions=SESSIONS)


@pytest.fixture(scope="module")
def seeded(tmp_path_factory) -> Path:
    home = tmp_path_factory.mktemp("local-minute-market")
    seed_market_data(home)
    seed_minute30(home, _minute_frame())
    return home


@pytest.fixture
def market(tmp_path, seeded) -> Path:
    home = tmp_path / "market"
    shutil.copytree(seeded, home)
    return home


def _read(home: Path, *, assets: list[str] | None = None, warmup: int = 0):
    return read_local_store_minute_market(
        home,
        assets=[ASSET] if assets is None else assets,
        start=START,
        end=END,
        warmup_sessions=warmup,
    )


def _edit_minute_close(home: Path, moment: dt.datetime, delta: float = 0.05) -> None:
    path = home / MINUTE_PART
    frame = pl.read_parquet(path)
    edited = frame.with_columns(
        pl.when((pl.col("asset") == ASSET) & (pl.col("date") == moment))
        .then(pl.col("close") + delta)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    assert edited["close"].sum() != frame["close"].sum()
    edited.write_parquet(path)


def test_a_closed_30m_market_signs_all_eight_slots_with_its_own_prefix(market):
    frames = _read(market)

    assert is_local_digest(frames.snapshot.digest)
    assert frames.snapshot.digest.startswith("local-30m:")
    assert frames.snapshot.interval == "30m"
    assert frames.snapshot.assets == (ASSET,)
    assert frames.snapshot.minute_rows == len(SESSIONS) * len(MINUTE_SLOT_TIMES)
    assert len(frames.snapshot.slots) == len(SESSIONS) * len(MINUTE_SLOT_TIMES)
    assert frames.snapshot.slots[0] == "2024-01-02T10:00:00"
    assert {table.name for table in frames.snapshot.tables} >= {"bars:1d", "bars:30m"}


def test_the_same_closed_bytes_yield_the_same_digest(market):
    first = _read(market)
    second = _read(market)

    assert first.snapshot.digest == second.snapshot.digest
    assert first.minute is not None and second.minute is not None
    assert first.minute.equals(second.minute)


def test_editing_one_closed_minute_bar_changes_the_digest(market):
    before = _read(market)
    _edit_minute_close(market, dt.datetime(2024, 1, 5, 14, 0))
    after = _read(market)

    assert after.snapshot.digest != before.snapshot.digest
    assert after.snapshot.assets == before.snapshot.assets
    assert after.snapshot.slots == before.snapshot.slots


def test_the_daily_and_30m_markets_are_distinct_identities(market):
    daily = read_local_store_market(
        market, assets=[ASSET], start=START, end=END, warmup_sessions=0
    )
    minute = _read(market)

    assert daily.snapshot.digest.startswith("local-daily:")
    assert minute.snapshot.digest.startswith("local-30m:")
    assert daily.snapshot.digest != minute.snapshot.digest


def test_a_missing_closed_slot_is_named_not_filled(market):
    path = market / MINUTE_PART
    frame = pl.read_parquet(path).filter(
        ~(
            (pl.col("asset") == ASSET)
            & (pl.col("date") == dt.datetime(2024, 1, 4, 11, 0))
        )
    )
    frame.write_parquet(path)

    with pytest.raises(LocalMarketIncomplete, match="缺少 30 分钟已收盘 bar"):
        _read(market)


def test_a_forming_or_non_slot_bar_is_refused(market):
    path = market / MINUTE_PART
    frame = pl.read_parquet(path).with_columns(
        pl.when(
            (pl.col("asset") == ASSET)
            & (pl.col("date") == dt.datetime(2024, 1, 4, 10, 30))
        )
        .then(pl.lit(dt.datetime(2024, 1, 4, 10, 15)))
        .otherwise(pl.col("date"))
        .alias("date")
    )
    frame.write_parquet(path)

    with pytest.raises(LocalMarketIncomplete, match="未闭合或非标准槽位"):
        _read(market)


@pytest.mark.parametrize(
    ("column", "value"),
    (
        ("close", float("inf")),
        ("open", float("inf")),
        ("volume", float("nan")),
        ("amount", float("inf")),
    ),
)
def test_non_finite_minute_values_are_refused_by_the_local_store_reader(
    market, column: str, value: float
):
    path = market / MINUTE_PART
    frame = pl.read_parquet(path).with_columns(
        pl.when(
            (pl.col("asset") == ASSET)
            & (pl.col("date") == dt.datetime(2024, 1, 2, 10, 0))
        )
        .then(pl.lit(value))
        .otherwise(pl.col(column))
        .alias(column)
    )
    frame.write_parquet(path)

    with pytest.raises(LocalMarketIncomplete, match=f"非有限.*{column}=1"):
        _read(market)


@pytest.mark.parametrize(
    ("column", "value"), (("adjust", float("inf")), ("up_limit", float("nan")))
)
def test_non_finite_daily_reference_values_are_refused(market, column: str, value: float):
    path = market / "data/bars/daily/partition_key_year=2024/partition_key_month=01/part-0.parquet"
    frame = pl.read_parquet(path).with_columns(
        pl.when((pl.col("asset") == ASSET) & (pl.col("date") == SESSIONS[0]))
        .then(pl.lit(value))
        .otherwise(pl.col(column))
        .alias(column)
    )
    frame.write_parquet(path)

    with pytest.raises(LocalMarketIncomplete, match=f"非有限.*{column}=1"):
        _read(market)


def test_zero_volume_and_amount_keep_their_existing_semantics(market):
    path = market / MINUTE_PART
    frame = pl.read_parquet(path).with_columns(
        pl.when(
            (pl.col("asset") == ASSET)
            & (pl.col("date") == dt.datetime(2024, 1, 2, 10, 0))
        )
        .then(0.0)
        .otherwise(pl.col("volume"))
        .alias("volume"),
        pl.when(
            (pl.col("asset") == ASSET)
            & (pl.col("date") == dt.datetime(2024, 1, 2, 10, 0))
        )
        .then(0.0)
        .otherwise(pl.col("amount"))
        .alias("amount"),
    )
    frame.write_parquet(path)

    signed = _read(market)

    assert signed.minute is not None
    first = signed.minute.filter(pl.col("date") == dt.datetime(2024, 1, 2, 10, 0))
    assert first["volume"].item() == 0.0
    assert first["amount"].item() == 0.0


def test_standard_timestamp_does_not_prove_a_current_bar_is_closed(market, monkeypatch):
    from quantide.service import local_minute_snapshot

    monkeypatch.setattr(
        local_minute_snapshot,
        "_local_now",
        lambda: dt.datetime(2024, 1, 2, 10, 15),
    )

    with pytest.raises(LocalMarketIncomplete, match="未收盘或未来 bar.*10:30"):
        _read(market)


def test_the_last_closed_slot_is_accepted_after_the_close(market, monkeypatch):
    from quantide.service import local_minute_snapshot

    monkeypatch.setattr(
        local_minute_snapshot,
        "_local_now",
        lambda: dt.datetime(2024, 1, 2, 15, 1),
    )
    daily = pl.read_parquet(
        market
        / "data/bars/daily/partition_key_year=2024/partition_key_month=01/part-0.parquet"
    ).filter(pl.col("date") == SESSIONS[0])
    minute = _minute_frame().filter(pl.col("date").dt.date() == SESSIONS[0])

    frames = sign_local_minute(
        minute,
        daily,
        assets=[ASSET],
        window_start=SESSIONS[0],
        end=SESSIONS[0],
        sessions=(SESSIONS[0],),
        history_start=SESSIONS[0],
        calendar_days=(SESSIONS[0],),
    )

    assert frames.snapshot.digest.startswith("local-30m:")
    assert frames.snapshot.minute_rows == len(MINUTE_SLOT_TIMES)


def test_a_minute_bar_without_its_daily_reference_is_refused(seeded):
    minute = _minute_frame()
    daily = (
        pl.read_parquet(seeded / "data/bars/daily/partition_key_year=2024/partition_key_month=01/part-0.parquet")
        .filter(pl.col("date").is_in(list(SESSIONS[1:])))
    )

    with pytest.raises(LocalMarketIncomplete, match="缺少日线复权/涨跌停/ST"):
        sign_local_minute(
            minute,
            daily,
            assets=[ASSET],
            window_start=SESSIONS[1],
            end=END,
            sessions=SESSIONS[1:],
            history_start=START,
            calendar_days=SESSIONS,
        )


def test_the_materialised_30m_market_round_trips_its_digest(market, tmp_path):
    frames = _read(market)
    directory = write_local_market(frames, tmp_path / "materialised")

    restored = read_materialized_market(directory)

    assert restored.snapshot.digest == frames.snapshot.digest
    assert restored.snapshot.interval == "30m"
    assert restored.minute is not None and frames.minute is not None
    assert restored.minute.equals(frames.minute)
    assert materialized_slots(directory, START, END) == tuple(
        dt.datetime.fromisoformat(value) for value in frames.snapshot.slots
    )


def test_a_materialised_market_refuses_a_closed_minute_bar_that_moved(market, tmp_path):
    frames = _read(market)
    directory = write_local_market(frames, tmp_path / "materialised")
    path = directory / "minute30.parquet"
    pl.read_parquet(path).with_columns((pl.col("close") + 1.0).alias("close")).write_parquet(
        path
    )

    with pytest.raises(LocalMarketIncomplete, match="内容与签名不符"):
        read_materialized_market(directory)


def test_a_materialised_30m_market_requires_its_minute_file(market, tmp_path):
    frames = _read(market)
    directory = write_local_market(frames, tmp_path / "materialised")
    (directory / "minute30.parquet").unlink()

    with pytest.raises(LocalMarketIncomplete, match="缺少文件：minute30.parquet"):
        read_materialized_market(directory)
