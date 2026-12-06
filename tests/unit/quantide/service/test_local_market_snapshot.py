"""Local daily snapshot: content digest, and fail-closed on incomplete local bars."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.data.models.daily_bars import DailyBars
from quantide.service.local_market_snapshot import (
    LocalMarketIncomplete,
    materialized_sessions,
    read_local_daily_snapshot,
    read_local_store_market,
    read_materialized_market,
    sign_local_daily,
    write_local_market,
)

ASSETS = ("000001.SZ", "600000.SH")
SESSIONS = tuple(
    dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8)
)


@pytest.fixture(autouse=True)
def _restore_data_singletons():
    """Leave ``daily_bars``/``calendar`` exactly as this module found them.

    ``DailyBars`` is a process-wide singleton; connecting it to a tmp store here
    would otherwise leak into later tests that assert on its initial state.
    """
    from quantide.data.models.calendar import calendar
    from quantide.data.models.daily_bars import daily_bars

    daily_state = (daily_bars._initialized, daily_bars._calendar)
    calendar_state = (
        calendar._path,
        calendar._data,
        calendar.day_frames,
        calendar.week_frames,
        calendar.month_frames,
    )
    yield
    daily_bars._initialized, daily_bars._calendar = daily_state
    (
        calendar._path,
        calendar._data,
        calendar.day_frames,
        calendar.week_frames,
        calendar.month_frames,
    ) = calendar_state


def _bars() -> pl.DataFrame:
    rows = []
    for asset_index, asset in enumerate(ASSETS):
        for index, day in enumerate(SESSIONS):
            close = 10.0 + asset_index + index * 0.5
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": close - 0.1,
                    "high": close + 0.2,
                    "low": close - 0.3,
                    "close": close,
                    "volume": 1_000_000.0 + index,
                    "amount": 10_000_000.0 + index,
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": round(close * 1.1, 2),
                    "down_limit": round(close * 0.9, 2),
                }
            )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def _calendar(root: Path) -> Path:
    path = root / "calendar.parquet"
    pl.DataFrame({"date": list(SESSIONS)}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1, dtype=pl.Int64).alias("is_open")
    ).write_parquet(path)
    return path


def _store(root: Path, frame: pl.DataFrame) -> Path:
    path = root / "daily_bars.parquet"
    frame.write_parquet(path)
    return path


def _read(store: Path, calendar: Path, *, assets=ASSETS):
    reader = DailyBars()
    reader.connect(store, calendar, fetch_missing=False)
    return read_local_daily_snapshot(
        reader,
        assets=list(assets),
        window_start=SESSIONS[0],
        end=SESSIONS[-1],
        sessions=SESSIONS,
    )


def test_unchanged_local_content_yields_a_stable_local_digest(tmp_path):
    calendar = _calendar(tmp_path)
    store = _store(tmp_path, _bars())

    first = _read(store, calendar)
    second = _read(store, calendar)

    assert first.digest == second.digest
    assert first.digest.startswith("local-daily:")
    assert first.source == "local_store"
    assert first.rows == len(ASSETS) * len(SESSIONS)
    assert first.assets == tuple(sorted(ASSETS))


def test_changing_one_price_on_the_same_store_path_changes_the_digest(tmp_path):
    calendar = _calendar(tmp_path)
    store = _store(tmp_path, _bars())
    before = _read(store, calendar)

    edited = _bars().with_columns(
        pl.when((pl.col("asset") == "600000.SH") & (pl.col("date") == SESSIONS[2]))
        .then(pl.col("close") + 0.01)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    _store(tmp_path, edited)
    after = _read(store, calendar)

    assert after.digest != before.digest
    assert after.assets == before.assets
    assert after.window_start == before.window_start and after.end == before.end


def test_changing_the_universe_or_window_changes_the_digest(tmp_path):
    calendar = _calendar(tmp_path)
    store = _store(tmp_path, _bars())
    both = _read(store, calendar)
    one = _read(store, calendar, assets=ASSETS[:1])

    assert one.digest != both.digest
    assert one.assets == (ASSETS[0],)


def test_missing_required_column_is_reported_and_not_signed(tmp_path):
    calendar = _calendar(tmp_path)
    store = _store(tmp_path, _bars().drop("is_st"))

    with pytest.raises(LocalMarketIncomplete, match="is_st"):
        _read(store, calendar)


def test_a_missing_session_for_one_asset_is_incomplete_not_filled(tmp_path):
    calendar = _calendar(tmp_path)
    frame = _bars().filter(~((pl.col("asset") == "600000.SH") & (pl.col("date") == SESSIONS[1])))
    store = _store(tmp_path, frame)

    with pytest.raises(LocalMarketIncomplete, match="缺少 1 个交易日行情"):
        _read(store, calendar)


def test_a_zero_price_limit_is_not_filled_into_a_usable_snapshot(tmp_path):
    calendar = _calendar(tmp_path)
    frame = _bars().with_columns(
        pl.when((pl.col("asset") == "000001.SZ") & (pl.col("date") == SESSIONS[0]))
        .then(0.0)
        .otherwise(pl.col("up_limit"))
        .alias("up_limit")
    )
    store = _store(tmp_path, frame)

    with pytest.raises(LocalMarketIncomplete, match="up_limit<=0"):
        _read(store, calendar)


def test_a_null_field_is_reported_and_not_forward_filled(tmp_path):
    calendar = _calendar(tmp_path)
    frame = _bars().with_columns(
        pl.when((pl.col("asset") == "000001.SZ") & (pl.col("date") == SESSIONS[3]))
        .then(None)
        .otherwise(pl.col("is_st"))
        .alias("is_st")
    )
    store = _store(tmp_path, frame)

    with pytest.raises(LocalMarketIncomplete, match="is_st=1"):
        _read(store, calendar)


# --------------------------------------------------------------- local store I/O

WARMUP = 3
WINDOW = SESSIONS[WARMUP:]
HISTORY = SESSIONS[:WARMUP]


def _seed_store(root: Path, *, assets=ASSETS, bars: pl.DataFrame | None = None) -> Path:
    """Write a minimal ``data/`` home the way the real store lays it out."""
    data = root / "data"
    (data / "bars" / "daily").mkdir(parents=True, exist_ok=True)
    _calendar(data)
    frame = _bars() if bars is None else bars
    frame = frame.filter(pl.col("asset").is_in(list(assets)))
    frame.sort(["asset", "date"]).write_parquet(data / "bars" / "daily" / "part-0.parquet")
    return root


def _read_store(root: Path, *, assets=ASSETS, start=WINDOW[0], end=WINDOW[-1]):
    universe = None if assets is None else list(assets)
    return read_local_store_market(
        root, assets=universe, start=start, end=end, warmup_sessions=WARMUP
    )


def test_the_store_read_signs_the_window_plus_the_requested_warmup(tmp_path):
    frames = _read_store(_seed_store(tmp_path))

    assert frames.snapshot.window_start == WINDOW[0]
    assert frames.snapshot.history_start == HISTORY[0]
    assert frames.snapshot.warmup_sessions == WARMUP
    assert frames.snapshot.session_dates == SESSIONS
    assert frames.daily["date"].min() == HISTORY[0]


def test_warmup_rows_are_signed_but_do_not_need_price_limits(tmp_path):
    """A provider may record "no limit" for old history; only the window must have it."""
    frame = _bars().with_columns(
        pl.when(pl.col("date").is_in(list(HISTORY)))
        .then(0.0)
        .otherwise(pl.col("down_limit"))
        .alias("down_limit")
    )
    frames = _read_store(_seed_store(tmp_path, bars=frame))

    assert frames.snapshot.session_dates == SESSIONS


def test_a_missing_window_limit_still_refuses_the_store(tmp_path):
    frame = _bars().with_columns(
        pl.when(pl.col("date") == WINDOW[1])
        .then(0.0)
        .otherwise(pl.col("down_limit"))
        .alias("down_limit")
    )
    with pytest.raises(LocalMarketIncomplete, match="down_limit<=0"):
        _read_store(_seed_store(tmp_path, bars=frame))


def test_an_asset_that_does_not_cover_the_window_is_excluded_not_filled(tmp_path):
    frame = _bars().filter(
        ~((pl.col("asset") == "600000.SH") & (pl.col("date") == WINDOW[1]))
    )
    frames = _read_store(_seed_store(tmp_path, bars=frame), assets=None)

    assert frames.snapshot.assets == ("000001.SZ",)
    assert frames.snapshot.excluded_assets == 1


def test_missing_daily_basic_is_recorded_as_absent_not_invented(tmp_path):
    frames = _read_store(_seed_store(tmp_path))
    tables = {table.name: table for table in frames.snapshot.tables}

    assert tables["daily_basic"].present is False
    assert tables["daily_basic"].rows == 0
    assert frames.daily_basic.is_empty()
    assert tables["bars:1d"].present is True


def test_materialised_market_round_trips_the_same_digest(tmp_path):
    frames = _read_store(_seed_store(tmp_path / "store"))
    directory = write_local_market(frames, tmp_path / "materialised")

    restored = read_materialized_market(directory)

    assert restored.snapshot.digest == frames.snapshot.digest
    assert restored.snapshot.assets == frames.snapshot.assets
    assert restored.daily.equals(frames.daily)
    assert materialized_sessions(directory, WINDOW[0], WINDOW[-1]) == WINDOW


def test_a_materialised_market_refuses_a_bar_that_moved(tmp_path):
    frames = _read_store(_seed_store(tmp_path / "store"))
    directory = write_local_market(frames, tmp_path / "materialised")
    daily = directory / "daily.parquet"
    pl.read_parquet(daily).with_columns((pl.col("close") + 1.0).alias("close")).write_parquet(
        daily
    )

    with pytest.raises(LocalMarketIncomplete, match="内容与签名不符"):
        read_materialized_market(directory)


def test_a_materialised_market_refuses_a_deleted_file(tmp_path):
    frames = _read_store(_seed_store(tmp_path / "store"))
    directory = write_local_market(frames, tmp_path / "materialised")
    (directory / "snapshot.json").unlink()

    with pytest.raises(LocalMarketIncomplete, match="缺少文件"):
        read_materialized_market(directory)


def test_signing_the_same_frames_twice_is_deterministic(tmp_path):
    frame = _bars()
    first = sign_local_daily(
        frame, assets=ASSETS, window_start=WINDOW[0], end=WINDOW[-1], sessions=WINDOW
    )
    shuffled = frame.sample(fraction=1.0, shuffle=True, seed=7)
    second = sign_local_daily(
        shuffled, assets=ASSETS, window_start=WINDOW[0], end=WINDOW[-1], sessions=WINDOW
    )

    assert first.snapshot.digest == second.snapshot.digest
    assert first.daily.equals(second.daily)


def test_a_partial_warmup_is_refused_not_silently_shortened(tmp_path):
    """R-09: some-but-too-little pre-window history is a gap, not a silent clamp."""
    root = _seed_store(tmp_path)
    with pytest.raises(LocalMarketIncomplete, match="预热历史不足"):
        read_local_store_market(
            root,
            assets=list(ASSETS),
            start=WINDOW[0],
            end=WINDOW[-1],
            warmup_sessions=WARMUP + 5,
        )


def test_zero_pre_window_history_raises_when_warmup_requested(tmp_path):
    """N-11: declared warmup > 0 with zero pre-window history must raise."""
    root = _seed_store(tmp_path)
    with pytest.raises(LocalMarketIncomplete, match="预热历史不足"):
        read_local_store_market(
            root,
            assets=list(ASSETS),
            start=SESSIONS[0],
            end=SESSIONS[-1],
            warmup_sessions=WARMUP + 5,
        )


def test_zero_warmup_succeeds_without_pre_window_history(tmp_path):
    """N-11: strategy declaring zero warmup passes without pre-window history."""
    root = _seed_store(tmp_path)
    frames = read_local_store_market(
        root,
        assets=list(ASSETS),
        start=SESSIONS[0],
        end=SESSIONS[-1],
        warmup_sessions=0,
    )
    assert frames.snapshot.warmup_sessions == 0


def test_calendar_dates_before_bars_cannot_fake_warmup(tmp_path):
    """N-11: calendar dates without actual bar rows before start fail warmup check."""
    root = _seed_store(tmp_path)
    extra_dates = [
        dt.date(2023, 12, d) for d in (1, 4, 5, 6, 7, 8, 11, 12, 13, 14, 15, 18, 19, 20)
    ] + list(SESSIONS)
    pl.DataFrame({"date": extra_dates}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1, dtype=pl.Int64).alias("is_open")
    ).write_parquet(root / "data" / "calendar.parquet")

    with pytest.raises(LocalMarketIncomplete, match="预热历史不足"):
        read_local_store_market(
            root,
            assets=list(ASSETS),
            start=SESSIONS[0],
            end=SESSIONS[-1],
            warmup_sessions=10,
        )


LIFECYCLE_SESSIONS = tuple(
    dt.date(2024, 1, day) for day in (2, 3, 4, 5, 8, 9, 10, 11)
)
LIFECYCLE_HISTORY = LIFECYCLE_SESSIONS[:3]
LIFECYCLE_WINDOW = LIFECYCLE_SESSIONS[3:]


def _lifecycle_bar_row(asset: str, day: dt.date, close: float, volume: float = 1_000_000.0) -> dict:
    amount = 0.0 if volume == 0.0 else close * volume
    return {
        "date": day,
        "asset": asset,
        "open": close,
        "high": round(close * 1.01, 2),
        "low": round(close * 0.99, 2),
        "close": close,
        "volume": float(volume),
        "amount": float(amount),
        "adjust": 1.0,
        "is_st": False,
        "up_limit": round(close * 1.1, 2),
        "down_limit": round(close * 0.9, 2),
    }


def _seed_lifecycle_store(
    root: Path,
    *,
    suspend_mode: str = "zero_volume",
    extra_suspension_rows: list[tuple[dt.date, str]] | None = None,
) -> Path:
    """Create a store with normal, suspended, newly-listed, and delisted assets."""
    data = root / "data"
    (data / "bars" / "daily").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"date": list(LIFECYCLE_SESSIONS)}).with_columns(
        pl.col("date").cast(pl.Date), pl.lit(1, dtype=pl.Int64).alias("is_open")
    ).write_parquet(data / "calendar.parquet")

    suspended_days = {LIFECYCLE_WINDOW[1], LIFECYCLE_WINDOW[2]}
    new_ipo_date = LIFECYCLE_WINDOW[1]
    delist_in_window = LIFECYCLE_WINDOW[-1]
    delist_before_window = LIFECYCLE_WINDOW[0]

    stock_list = pl.DataFrame(
        {
            "asset": ["000001.SZ", "600000.SH", "301551.SZ", "300262.SZ", "000999.SZ"],
            "name": ["平安银行", "浦发银行", "无线传媒", "退市示例", "早退示例"],
            "list_date": [
                dt.date(1991, 4, 3),
                dt.date(1999, 11, 10),
                new_ipo_date,
                dt.date(2011, 9, 16),
                dt.date(2000, 1, 5),
            ],
            "delist_date": [None, None, None, delist_in_window, delist_before_window],
        }
    ).with_columns(
        pl.col("list_date").cast(pl.Date),
        pl.col("delist_date").cast(pl.Date),
    )
    stock_list.write_parquet(data / "stock_list.parquet")

    rows: list[dict] = []
    suspensions: list[dict] = []
    for index, day in enumerate(LIFECYCLE_SESSIONS):
        rows.append(_lifecycle_bar_row("000001.SZ", day, 10.0 + index * 0.1))
        if day in suspended_days:
            if suspend_mode == "zero_volume":
                rows.append(_lifecycle_bar_row("600000.SH", day, 8.2, volume=0.0))
            else:
                suspensions.append({"date": day, "asset": "600000.SH"})
        else:
            rows.append(_lifecycle_bar_row("600000.SH", day, 8.0 + index * 0.1))
        if day >= new_ipo_date:
            rows.append(_lifecycle_bar_row("301551.SZ", day, 20.0 + index * 0.2))
        if day < delist_in_window:
            rows.append(_lifecycle_bar_row("300262.SZ", day, 5.0 + index * 0.05))
        if day < delist_before_window:
            rows.append(_lifecycle_bar_row("000999.SZ", day, 4.0 + index * 0.05))

    if extra_suspension_rows:
        for day, asset in extra_suspension_rows:
            suspensions.append({"date": day, "asset": asset})

    pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date)).sort(
        ["asset", "date"]
    ).write_parquet(data / "bars" / "daily" / "part-0.parquet")

    if suspensions:
        pl.DataFrame(suspensions).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
            data / "suspensions.parquet"
        )
    return root


def test_auto_universe_keeps_suspended_newly_listed_and_delisted_assets(tmp_path):
    """R-08: auto universe must retain suspended, IPO, and in-window delisted names."""
    root = _seed_lifecycle_store(tmp_path / "zero-vol", suspend_mode="zero_volume")
    frames = read_local_store_market(
        root,
        assets=None,
        start=LIFECYCLE_WINDOW[0],
        end=LIFECYCLE_WINDOW[-1],
        warmup_sessions=len(LIFECYCLE_HISTORY),
    )

    assert set(frames.snapshot.assets) == {
        "000001.SZ",
        "300262.SZ",
        "301551.SZ",
        "600000.SH",
    }
    assert "000999.SZ" not in frames.snapshot.assets
    tables = {table.name: table for table in frames.snapshot.tables}
    assert tables["suspensions"].present is True
    assert tables["suspensions"].rows == 2


def test_suspension_state_and_suspended_bar_change_snapshot_digest(tmp_path):
    """R-08: changing suspension markers or suspended-day bars moves the digest."""
    base_root = _seed_lifecycle_store(tmp_path / "base", suspend_mode="zero_volume")
    base = read_local_store_market(
        base_root,
        assets=None,
        start=LIFECYCLE_WINDOW[0],
        end=LIFECYCLE_WINDOW[-1],
        warmup_sessions=len(LIFECYCLE_HISTORY),
    )

    bars_path = base_root / "data" / "bars" / "daily" / "part-0.parquet"
    edited_close = pl.read_parquet(bars_path).with_columns(
        pl.when((pl.col("asset") == "600000.SH") & (pl.col("date") == LIFECYCLE_WINDOW[1]))
        .then(pl.col("close") + 0.5)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    edited_close.write_parquet(bars_path)
    after_price_edit = read_local_store_market(
        base_root,
        assets=None,
        start=LIFECYCLE_WINDOW[0],
        end=LIFECYCLE_WINDOW[-1],
        warmup_sessions=len(LIFECYCLE_HISTORY),
    )
    assert after_price_edit.snapshot.digest != base.snapshot.digest

    # Omitted-row + explicit suspension table round-trips and detects tampering.
    omitted_root = _seed_lifecycle_store(tmp_path / "omitted", suspend_mode="omitted_marked")
    omitted = read_local_store_market(
        omitted_root,
        assets=["000001.SZ", "600000.SH", "301551.SZ", "300262.SZ"],
        start=LIFECYCLE_WINDOW[0],
        end=LIFECYCLE_WINDOW[-1],
        warmup_sessions=len(LIFECYCLE_HISTORY),
    )
    mat_dir = write_local_market(omitted, tmp_path / "materialized")
    restored = read_materialized_market(mat_dir)
    assert restored.snapshot.digest == omitted.snapshot.digest

    # Changing a suspension status (turning 600000.SH WINDOW[1] into active) alters digest.
    restored_active = edited_close.with_columns(
        pl.when((pl.col("asset") == "600000.SH") & (pl.col("date") == LIFECYCLE_WINDOW[1]))
        .then(1_000_000.0)
        .otherwise(pl.col("volume"))
        .alias("volume")
    )
    restored_active.write_parquet(bars_path)
    after_resume = read_local_store_market(
        base_root,
        assets=None,
        start=LIFECYCLE_WINDOW[0],
        end=LIFECYCLE_WINDOW[-1],
        warmup_sessions=len(LIFECYCLE_HISTORY),
    )
    assert after_resume.snapshot.digest != after_price_edit.snapshot.digest


def test_explicit_universe_allows_suspension_and_ipo_but_rejects_true_gap(tmp_path):
    """R-08: explicit pools allow suspensions/IPOs/delists, while real gaps raise with details."""
    root = _seed_lifecycle_store(tmp_path / "explicit", suspend_mode="omitted_marked")
    frames = read_local_store_market(
        root,
        assets=["000001.SZ", "600000.SH", "301551.SZ", "300262.SZ"],
        start=LIFECYCLE_WINDOW[0],
        end=LIFECYCLE_WINDOW[-1],
        warmup_sessions=len(LIFECYCLE_HISTORY),
    )
    assert frames.snapshot.digest.startswith("local-daily:")

    # Removing explicit suspension marks makes the omitted bar a real unexplained gap.
    (root / "data" / "suspensions.parquet").unlink()
    with pytest.raises(LocalMarketIncomplete) as exc_info:
        read_local_store_market(
            root,
            assets=["000001.SZ", "600000.SH", "301551.SZ", "300262.SZ"],
            start=LIFECYCLE_WINDOW[0],
            end=LIFECYCLE_WINDOW[-1],
            warmup_sessions=len(LIFECYCLE_HISTORY),
        )
    msg = str(exc_info.value)
    assert "600000.SH" in msg
    assert LIFECYCLE_WINDOW[1].isoformat() in msg

    # Deleting every asset's bars on one trading session raises whole-market gap error.
    all_gone_root = _seed_lifecycle_store(tmp_path / "whole-day-gone", suspend_mode="zero_volume")
    bars_path = all_gone_root / "data" / "bars" / "daily" / "part-0.parquet"
    pl.read_parquet(bars_path).filter(pl.col("date") != LIFECYCLE_WINDOW[2]).write_parquet(
        bars_path
    )
    with pytest.raises(LocalMarketIncomplete) as day_exc:
        read_local_store_market(
            all_gone_root,
            assets=["000001.SZ", "600000.SH"],
            start=LIFECYCLE_WINDOW[0],
            end=LIFECYCLE_WINDOW[-1],
            warmup_sessions=len(LIFECYCLE_HISTORY),
        )
    assert LIFECYCLE_WINDOW[2].isoformat() in str(day_exc.value)


def test_window_index_weight_is_signed_materialized_and_scoped(tmp_path):
    """R-11: window + PIT index weights enter snapshot digest and materialize to index_weight.parquet."""
    from quantide.data.models.calendar import Calendar
    from quantide.data.stores.index_weight import IndexWeightStore

    root = _seed_store(tmp_path / "store")
    cal = Calendar()
    cal.load(root / "data" / "calendar.parquet", fetch_missing=False)
    iw_store = IndexWeightStore(root / "data" / "index_weight", cal)
    # Include a pre-window PIT snapshot, an in-window snapshot, and a post-window future snapshot.
    iw_rows = pl.DataFrame(
        {
            "date": [HISTORY[0], WINDOW[0], dt.date(2024, 2, 15)],
            "index_code": ["000300.SH", "000300.SH", "000300.SH"],
            "con_code": ["000001.SZ", "600000.SH", "000001.SZ"],
            "weight": [0.5, 0.4, 0.9],
        }
    ).with_columns(pl.col("date").cast(pl.Date))
    iw_store.append_data(iw_rows)

    before = read_local_store_market(
        root, assets=list(ASSETS), start=WINDOW[0], end=WINDOW[-1], warmup_sessions=WARMUP
    )
    tables = {table.name: table for table in before.snapshot.tables}
    assert tables["index_weight"].present is True
    assert tables["index_weight"].rows == 2  # future 2024-02-15 row excluded from slice

    directory = write_local_market(before, tmp_path / "materialized")
    assert (directory / "index_weight.parquet").exists()
    restored = read_materialized_market(directory)
    assert restored.snapshot.digest == before.snapshot.digest

    # Editing an out-of-window future row must NOT alter the digest.
    iw_store.append_data(
        pl.DataFrame(
            {
                "date": [dt.date(2024, 2, 15)],
                "index_code": ["000300.SH"],
                "con_code": ["000001.SZ"],
                "weight": [0.75],
            }
        ).with_columns(pl.col("date").cast(pl.Date))
    )
    unchanged = read_local_store_market(
        root, assets=list(ASSETS), start=WINDOW[0], end=WINDOW[-1], warmup_sessions=WARMUP
    )
    assert unchanged.snapshot.digest == before.snapshot.digest

    # Editing an in-window constituent weight MUST alter the digest.
    iw_store.append_data(
        pl.DataFrame(
            {
                "date": [WINDOW[0]],
                "index_code": ["000300.SH"],
                "con_code": ["600000.SH"],
                "weight": [0.65],
            }
        ).with_columns(pl.col("date").cast(pl.Date))
    )
    after = read_local_store_market(
        root, assets=list(ASSETS), start=WINDOW[0], end=WINDOW[-1], warmup_sessions=WARMUP
    )
    assert after.snapshot.digest != before.snapshot.digest

    # Tampering materialized index_weight.parquet must fail verification.
    mat_iw = directory / "index_weight.parquet"
    pl.read_parquet(mat_iw).with_columns((pl.col("weight") + 0.1).alias("weight")).write_parquet(
        mat_iw
    )
    with pytest.raises(LocalMarketIncomplete, match="内容与签名不符"):
        read_materialized_market(directory)
