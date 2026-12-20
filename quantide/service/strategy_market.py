"""The deterministic offline market a strategy wind-tunnel run replays on.

The committed sample set is a *fixture*, not market data: its calendar is a set
of discrete edge-case days and some names stop mid-window.  This module turns it
into a self-consistent market — a completed session grid, limits and adjustment
factors carried forward per asset, and only fully covered names — so a rejected
order means the strategy is wrong, not that the fixture had a hole.

Everything here is pure or scoped to a scratch directory; the caller connects
the real data singletons through :func:`offline_market`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

#: Sample files the offline market is assembled from.
SAMPLE_FILES: dict[str, str] = {
    "bars_1d": "bars_1d.parquet",
    "bars_30m": "bars_30m.parquet",
    "calendar": "calendar.parquet",
    "limit_price": "limit_price.parquet",
    "adj_factor": "adj_factor.parquet",
    "st_status": "st_status.parquet",
    "security_list": "security_list.parquet",
}
#: Default window per interval, counted in that interval's own sessions.
DEFAULT_WINDOWS: dict[str, int] = {"30m": 8, "1d": 120, "1M": 18}
#: Deterministic shock applied to every bar strictly after a truncation point.
FUTURE_PRICE_FACTOR = 1.37
FUTURE_VOLUME_FACTOR = 3.0


class TunnelEnvironmentError(RuntimeError):
    """The offline market cannot be assembled for the requested window."""


# --------------------------------------------------------------- sample market


def sample_root(explicit: str | Path | None = None) -> Path:
    """Return the fixture directory that supplies the offline market."""
    if explicit is not None:
        root = Path(explicit)
    else:
        from quantide.data.datasets.samples import bundled_sample_dir

        root = bundled_sample_dir()
    if not root.exists():
        raise TunnelEnvironmentError(f"离线样本目录不存在：{root}")
    missing = sorted(name for name, file in SAMPLE_FILES.items() if not (root / file).exists())
    if missing:
        raise TunnelEnvironmentError(f"离线样本缺少文件：{', '.join(missing)}")
    return root


def read_sample_frame(root: Path, key: str) -> pl.DataFrame:
    return pl.read_parquet(root / SAMPLE_FILES[key])


def _stock_only(frame: pl.DataFrame) -> pl.DataFrame:
    """Drop non-stock fixture rows (indices) from the tradable replay market."""
    if frame.is_empty() or "sec_type" not in frame.columns:
        return frame
    return frame.filter(pl.col("sec_type").cast(pl.Utf8) == "stock")


def daily_sessions(root: Path) -> list[dt.date]:
    dates = _stock_only(read_sample_frame(root, "bars_1d"))["date"].to_list()
    return sorted({value for value in dates if isinstance(value, dt.date)})


def monthly_sessions(root: Path) -> list[dt.date]:
    """Return actual calendar month-ends for 1M sample cutoffs."""
    from quantide.service.monthly_bars import monthly_grid

    calendar = read_sample_frame(root, "calendar")
    days = [
        value
        for value, is_open in zip(calendar["date"], calendar["is_open"], strict=True)
        if bool(is_open)
    ]
    return list(monthly_grid(days).values())


def minute_sessions(root: Path) -> list[dt.date]:
    dates = _stock_only(read_sample_frame(root, "bars_30m"))["date"].to_list()
    return sorted({value.date() for value in dates})


def asset_sessions(root: Path, key: str, as_date: bool) -> dict[str, set[dt.date]]:
    frame = _stock_only(read_sample_frame(root, key))
    grouped: dict[str, set[dt.date]] = {}
    for asset, value in zip(frame["asset"].to_list(), frame["date"].to_list(), strict=True):
        day = value.date() if as_date else value
        if isinstance(day, dt.date):
            grouped.setdefault(str(asset), set()).add(day)
    return grouped


def covered_tail(
    grid: Sequence[dt.date], coverage: Mapping[str, set[dt.date]], wanted: int, floor: int
) -> tuple[dt.date, dt.date]:
    """Latest window (up to ``wanted`` sessions) that at least ``floor`` assets cover.

    A window whose assets have holes would make the engine reject a *correct*
    order ("no data at ...") and the tunnel would report that as a strategy
    fault.  Shrinking to a covered window keeps the smoke evidence about the
    strategy; the whole grid is searched, not just its tail, because the sample
    set ends with a deliberately partial stretch.
    """
    count = min(wanted, len(grid))
    while count >= floor:
        for end_index in range(len(grid) - 1, count - 2, -1):
            window = grid[end_index - count + 1 : end_index + 1]
            covered = sum(1 for days in coverage.values() if all(day in days for day in window))
            if covered >= floor:
                return window[0], window[-1]
        count -= 1
    raise TunnelEnvironmentError("样本中没有足够标的共同覆盖的连续交易日窗口")


def as_datetime(value: Any) -> dt.datetime:
    """Promote a date to midnight without mangling an existing datetime."""
    if isinstance(value, dt.datetime):
        return value
    return dt.datetime.combine(value, dt.time.min)


def restrict_to_covered_assets(
    frame: pl.DataFrame, sessions: Sequence[Any], *, as_date: bool
) -> pl.DataFrame:
    """Keep only assets that have a bar on every session in ``sessions``.

    The sample set carries discrete rows, so some names stop mid-window.  An
    order for such a name is rejected by the engine with "no data", which would
    be reported as a *strategy* fault.  Restricting the offline market to fully
    covered names keeps the verdict about the strategy.
    """
    if frame.is_empty() or not sessions:
        return frame
    dtype = frame.schema["date"]
    if as_date or dtype == pl.Date:
        stamp: pl.Expr = pl.col("date")
        values: list[Any] = [
            value.date() if isinstance(value, dt.datetime) else value for value in sessions
        ]
        wanted = pl.Series("date", values, dtype=pl.Date)
    else:
        stamp = pl.col("date")
        values = [as_datetime(value) for value in sessions]
        wanted = pl.Series("date", values, dtype=dtype)
    present = (
        frame.select(stamp.alias("date"), pl.col("asset"))
        .unique()
        .filter(pl.col("date").is_in(wanted.implode()))
        .group_by("asset")
        .agg(pl.col("date").n_unique().alias("covered"))
    )
    keep = present.filter(pl.col("covered") == len(values))["asset"].to_list()
    return frame.filter(pl.col("asset").is_in(keep))


def contiguous_blocks(grid: Sequence[dt.date], max_gap_days: int = 10) -> list[list[dt.date]]:
    """Split a session grid where the calendar jumps by more than a holiday."""
    blocks: list[list[dt.date]] = []
    for day in grid:
        if blocks and (day - blocks[-1][-1]).days <= max_gap_days:
            blocks[-1].append(day)
        else:
            blocks.append([day])
    return blocks


def resolve_window(
    root: Path,
    interval: str,
    *,
    start: str | None = None,
    end: str | None = None,
    sessions: int | None = None,
) -> tuple[dt.date, dt.date]:
    """Pick the run window: explicit dates win, otherwise the data-bearing tail."""
    if start and end:
        return dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    wanted = max(1, sessions or DEFAULT_WINDOWS.get(interval, 60))
    if interval == "30m":
        coverage = asset_sessions(root, "bars_30m", as_date=True)
        grid = sorted({day for days in coverage.values() for day in days})
        return covered_tail(grid, coverage, wanted, min(2, len(coverage)))
    grid = daily_sessions(root)
    if interval == "1M":
        # The sample set is a set of discrete windows, so the monthly replay
        # must stay inside the newest *contiguous* block; a month spanning a
        # hole would make the engine reject a correct order.  The final data
        # month is reserved as the execution month for the last decision.
        blocks = contiguous_blocks(grid)
        usable_grid = blocks[-1] if blocks else []
        months = sorted({(day.year, day.month) for day in usable_grid})[:-1]
        if not months:
            raise TunnelEnvironmentError("样本中没有足够的连续月份窗口")
        last = months[-1]
        month_end = max(day for day in usable_grid if (day.year, day.month) == last)
        # Start from the block's beginning, not the requested month count: a
        # monthly model needs the earlier months as training history, and a
        # window that begins after them would have no model at its first
        # decision.
        del wanted
        return usable_grid[0], month_end
    coverage = asset_sessions(root, "bars_1d", as_date=False)
    return covered_tail(grid, coverage, wanted, min(5, len(coverage)))


def daily_with_aux(root: Path) -> pl.DataFrame:
    """Daily bars joined with the limit, adjustment and ST columns.

    The committed sample carries *discrete* rows for the datasets it exercises,
    so an asset can be missing a limit on a day the others have one.  The
    tunnel window must be tradable for every asset it can select, so limits and
    the adjustment factor are forward-filled per asset (never invented before
    an asset's first row) and only the missing ST flag defaults to ``False``.
    Index rows exist only for provider fixture coverage; the offline market
    keeps stocks because production index bars live in their own store.
    """
    from quantide.data.datasets.samples import read_sample

    bars = _stock_only(read_sample("bars:1d", root=root))
    if not {"up_limit", "down_limit"}.issubset(bars.columns):
        limits = read_sample_frame(root, "limit_price")
        bars = bars.join(
            limits.select(["date", "asset", "up_limit", "down_limit"]),
            on=["date", "asset"],
            how="left",
        )
    if "adjust" not in bars.columns:
        factors = read_sample_frame(root, "adj_factor")
        bars = bars.join(
            factors.select(["date", "asset", "adjust"]), on=["date", "asset"], how="left"
        )
    if "is_st" not in bars.columns:
        status = read_sample_frame(root, "st_status")
        bars = bars.join(
            status.select(["date", "asset", "is_st"]).unique(["date", "asset"]),
            on=["date", "asset"],
            how="left",
        )
    merged = bars.sort(["asset", "date"])
    merged = merged.with_columns(
        *(
            pl.col(name).forward_fill().backward_fill().over("asset")
            for name in ("up_limit", "down_limit", "adjust")
        )
    )
    return merged.with_columns(
        pl.col("date").cast(pl.Date),
        *(pl.col(name).cast(pl.Float64) for name in ("open", "high", "low", "close")),
        pl.col("volume").cast(pl.Float64),
        pl.col("amount").cast(pl.Float64),
        pl.col("up_limit").fill_null(0.0).cast(pl.Float64),
        pl.col("down_limit").fill_null(0.0).cast(pl.Float64),
        pl.col("adjust").fill_null(1.0).cast(pl.Float64),
        pl.col("is_st").fill_null(False).cast(pl.Boolean),
    ).sort(["date", "asset"])


def minute_window(root: Path, start: dt.date, end: dt.date) -> pl.DataFrame:
    """Return closed 30m bars with naive exchange-local timestamps."""
    bars = _stock_only(read_sample_frame(root, "bars_30m"))
    frame = bars.filter(
        (pl.col("date").dt.date() >= start) & (pl.col("date").dt.date() <= end)
    ).select(["date", "asset", "open", "high", "low", "close", "volume", "amount"])
    return frame.with_columns(
        pl.col("date").dt.replace_time_zone(None).cast(pl.Datetime("ms")),
        *(pl.col(name).cast(pl.Float64) for name in ("open", "high", "low", "close")),
        pl.col("volume").cast(pl.Float64),
        pl.col("amount").cast(pl.Float64),
    ).sort(["date", "asset"])


def write_calendar(root: Path, target: Path, sessions: Sequence[dt.date] | None = None) -> None:
    """Write a ``Calendar.load``-compatible grid with an integer ``is_open``.

    The committed sample calendar is deliberately discrete (it exists to check
    provider mapping, not to serve continuous sessions), so the grid starts
    from it and then *completes* the sample's own bar days.  Those are real
    trading sessions; adding them keeps the replay self-consistent instead of
    letting the calendar disagree with the bars it is asked to cover.
    """
    declared = (
        read_sample_frame(root, "calendar").select(["date", "is_open"]).unique("date", keep="last")
    )
    open_days = {value for value in declared.filter(pl.col("is_open"))["date"].to_list()}
    if sessions:
        open_days.update(sessions)
    calendar = pl.DataFrame({"date": sorted(open_days)}).with_columns(
        pl.col("date").cast(pl.Date),
        pl.lit(1, dtype=pl.Int64).alias("is_open"),
    )
    calendar.write_parquet(target)


def write_stock_list(root: Path, target: Path) -> None:
    _stock_only(read_sample_frame(root, "security_list")).write_parquet(target)


@contextmanager
def coverage_bypassed() -> Iterator[None]:
    """Disable the minute-coverage preflight for one scoped replay.

    The tunnel supplies its own complete market, so the preflight has nothing
    to add; patching it permanently would also disable it for every later
    caller in the same process (including the real backtest entry points).
    """
    from quantide.service import data_coverage

    original = data_coverage.validate_minute_backtest_coverage
    data_coverage.validate_minute_backtest_coverage = lambda *args, **kwargs: None
    try:
        yield
    finally:
        data_coverage.validate_minute_backtest_coverage = original


@contextmanager
def offline_market(
    daily: pl.DataFrame,
    minutes: pl.DataFrame | None,
    calendar_path: Path,
    stock_path: Path,
    scratch: Path,
) -> Iterator[None]:
    """Connect every real data singleton to the offline market, then restore.

    The production modules bind ``daily_bars``/``minute_bars`` by name at import
    time, so replacing module attributes would only patch some readers.  The
    singletons themselves are connected instead, which every reader sees.
    """
    from quantide.data.opening_factors import offline_replay

    restore = _connect_market(daily, minutes, calendar_path, stock_path, scratch)
    token = offline_replay.set(True)
    try:
        yield
    finally:
        offline_replay.reset(token)
        restore()


def _connect_market(
    daily: pl.DataFrame,
    minutes: pl.DataFrame | None,
    calendar_path: Path,
    stock_path: Path,
    scratch: Path,
) -> Any:
    """Point the singletons at the offline market and return an undo callback."""
    import quantide.data as data_package
    from quantide.data import install_index_weight_store
    from quantide.data.models.calendar import calendar
    from quantide.data.models.daily_bars import daily_bars
    from quantide.data.models.daily_basic import daily_basic
    from quantide.data.models.minute_bars import minute_bars
    from quantide.data.models.stocks import stock_list

    daily_path = scratch / "daily" / "part-0.parquet"
    daily_path.parent.mkdir(parents=True, exist_ok=True)
    daily.write_parquet(daily_path)
    _clear_strategy_caches()
    state = _MarketState(
        calendar=_calendar_snapshot(calendar),
        stock=stock_list.data,
        basic=(daily_basic._data, daily_basic._loaded),
        minutes=minute_bars._store,
        intents=_isolate_intents(scratch),
        daily=_daily_dates_snapshot(daily_bars),
        minute_store=data_package._minute_bars_store,
        index_weight=None,
    )
    calendar.load(calendar_path, fetch_missing=False)
    daily_bars.connect(daily_path, calendar_path, fetch_missing=False)
    stock_list.load(stock_path, fetch_missing=False)
    daily_basic.load(
        scratch / "daily_basic.parquet"
        if (scratch / "daily_basic.parquet").exists()
        else scratch / "absent-daily-basic.parquet"
    )
    state.minute_store = _connect_minutes(minutes, scratch)
    state.index_weight = install_index_weight_store(_isolate_index_weight(scratch, calendar))

    def restore() -> None:
        _restore_market(state)

    return restore


@dataclass
class _MarketState:
    """What the shared singletons looked like before a tunnel run."""

    calendar: dict[str, Any]
    stock: Any
    basic: tuple[Any, bool]
    minutes: Any
    intents: list[tuple[Any, Any]]
    daily: tuple[Any, Any]
    #: The package-level minute store the coverage preflight reads.
    minute_store: Any = None
    #: R-11: the package-level index-weight store the ``index_pit`` universe reads.
    index_weight: Any = None


def _restore_market(state: _MarketState) -> None:
    import quantide.data as data_package
    from quantide.data import install_index_weight_store
    from quantide.data.models.calendar import calendar
    from quantide.data.models.daily_bars import daily_bars
    from quantide.data.models.daily_basic import daily_basic
    from quantide.data.models.minute_bars import minute_bars
    from quantide.data.models.stocks import stock_list

    _daily_dates_restore(daily_bars, state.daily)
    daily_bars._initialized = False
    minute_bars._store = state.minutes
    data_package._minute_bars_store = state.minute_store
    install_index_weight_store(state.index_weight)
    for module, store in state.intents:
        module.monthly_intent_store = store
    _calendar_restore(calendar, state.calendar)
    stock_list._data = state.stock
    daily_basic._data, daily_basic._loaded = state.basic


def _clear_strategy_caches() -> None:
    """Drop the module-level caches keyed on the market that filled them."""
    from quantide.service.execution_clock import execution_clock
    from quantide.strategies.example import _ml_support, _ml_universe

    # The execution clock memoises the trading-day set from whichever calendar
    # was loaded first; a live strategy asks it whether today may be decided.
    execution_clock._trading_days = None

    for cache in (
        _ml_support._PANEL_CACHE,
        _ml_support._LABEL_CACHE,
        _ml_support._EXPLAIN_MODEL_CACHE,
        _ml_support._EXPLAIN_CROSS_SECTION_CACHE,
        _ml_universe._INDEX_POOL_CACHE,
    ):
        cache.clear()


def _daily_dates_snapshot(daily_bars: Any) -> tuple[Any, Any]:
    """Return the daily store's own date index and last-update stamp.

    ``connect()`` rebuilds them for the tunnel's market; leaving them behind
    would make the *next* reader believe the sample's dates are still loaded.
    """
    dates = getattr(daily_bars, "_dates", None)
    updated = getattr(daily_bars, "_last_update_time", None)
    return (dates, updated)


def _daily_dates_restore(daily_bars: Any, state: tuple[Any, Any]) -> None:
    dates, updated = state
    if dates is not None:
        daily_bars._dates = dates
    daily_bars._last_update_time = updated


def _calendar_snapshot(calendar: Any) -> dict[str, Any]:
    return {
        "path": calendar._path,
        "data": calendar._data,
        "day_frames": calendar.day_frames,
        "week_frames": calendar.week_frames,
        "month_frames": calendar.month_frames,
        "minute_frames": getattr(calendar, "minute_level_frames", None),
        "ticks": getattr(calendar, "ticks", None),
        "close_times": dict(getattr(calendar, "_close_times", {}) or {}),
    }


def _calendar_restore(calendar: Any, state: dict[str, Any]) -> None:
    calendar._path = state["path"]
    calendar._data = state["data"]
    calendar.day_frames = state["day_frames"]
    calendar.week_frames = state["week_frames"]
    calendar.month_frames = state["month_frames"]
    if hasattr(calendar, "_close_times"):
        calendar._close_times = dict(state.get("close_times") or {})


def _connect_minutes(minutes: pl.DataFrame | None, scratch: Path) -> Any:
    """Point the minute model and coverage store at the sliced bars.

    Returns the coverage store that was installed, so the caller can restore
    the package-level reference the preflight reads.
    """
    from quantide.data.models.calendar import calendar
    from quantide.data.models.minute_bars import minute_bars
    from quantide.data.stores.minute_bars import MinuteBarsStore

    if minutes is None:
        minute_bars._store = None
        return None
    import quantide.data as data_package

    store = MinuteBarsStore(scratch / "minute30", calendar)
    if not minutes.is_empty():
        store.append_data(minutes)
    minute_bars.connect(store)
    data_package._minute_bars_store = store
    return store


def _isolate_index_weight(scratch: Path, calendar: Any) -> Any:
    """Install a scratch index-weight store from the materialized window slice (R-11).

    Local signed replays materialize ``index_weight.parquet`` inside ``scratch``;
    this loader reads only that signed window slice without accessing any private
    global singleton or swallowing read errors.  Sample-fixture runs without a
    materialized constituent file receive an empty isolated store.
    """
    from quantide.data.stores.index_weight import IndexWeightStore
    from quantide.service.local_market_snapshot import MARKET_FILES

    isolated = IndexWeightStore(scratch / "index_weight", calendar)
    mat_path = scratch / MARKET_FILES["index_weight"]
    if mat_path.exists():
        rows = pl.read_parquet(mat_path)
        if not rows.is_empty():
            isolated.append_data(rows)
    return isolated


def _isolate_intents(scratch: Path) -> list[tuple[Any, Any]]:
    """Give the run a private monthly intent ledger; return what to restore.

    The ledger is process-global and durable, so a tunnel run must neither read
    intents left by a live account nor leave its own behind: otherwise two
    identical runs differ (S5) and a stale intent leaks into the next run.
    """
    from quantide.service.monthly_intents import MonthlyIntentStore

    modules = _intent_modules()
    previous = [(module, module.monthly_intent_store) for module in modules]
    isolated = MonthlyIntentStore(scratch / "intents.json")
    for module in modules:
        module.monthly_intent_store = isolated
    return previous


def _intent_modules() -> list[Any]:
    """Every module holding a by-name reference to the monthly intent ledger.

    The monthly strategies import ``monthly_intent_store`` at module import, so
    rebinding it in ``monthly_intents`` alone would leave them pointing at the
    live app-config ledger.
    """
    from quantide.service import monthly_intents
    from quantide.strategies.example import lightgbm_1m, monthly_ma

    return [monthly_intents, lightgbm_1m, monthly_ma]


def missing_sample_assets(config: dict[str, Any], daily: pl.DataFrame) -> tuple[str, ...]:
    """Compare explicit symbols with the replay market after its coverage filters."""
    from quantide.service.shadow_support import config_symbols

    symbols = config_symbols(config)
    if not symbols:
        return ()
    available = set(daily["asset"].unique().to_list())
    return tuple(sorted(set(symbols) - available))


def restrict_market(
    daily: pl.DataFrame,
    minutes: pl.DataFrame | None,
    start: dt.date,
    end: dt.date,
    interval: str,
) -> tuple[pl.DataFrame, pl.DataFrame | None]:
    """Keep the names that trade on every session of the window.

    The daily frame is always restricted (the engine reads limits and the
    adjustment factor from it for every 30m fill too); a 30m run additionally
    requires the same names to have a bar in every 30-minute slot.
    """
    daily_sessions = sorted({day for day in daily["date"].to_list() if start <= day <= end})
    daily = restrict_to_covered_assets(daily, daily_sessions, as_date=True)
    if minutes is None:
        return daily, None
    assets = set(daily["asset"].unique().to_list())
    minutes = minutes.filter(pl.col("asset").is_in(assets))
    slots = sorted(set(minutes["date"].to_list()))
    minutes = restrict_to_covered_assets(minutes, slots, as_date=False)
    if minutes.is_empty():
        raise TunnelEnvironmentError("30 分钟样本在该窗口没有任何完整覆盖的标的")
    keep = set(minutes["asset"].unique().to_list())
    return daily.filter(pl.col("asset").is_in(keep)), minutes


def prepare_request_market(
    root: Path,
    scratch: Path,
    start: dt.date,
    end: dt.date,
    interval: str,
    cutoff: str = "",
    *,
    cheat_on_close: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame | None, Path, Path]:
    """Build one run's offline market frames and the calendar/stock files."""
    calendar_path = scratch / "calendar.parquet"
    stock_path = scratch / "security_list.parquet"
    write_stock_list(root, stock_path)
    daily = daily_with_aux(root)
    minutes = minute_window(root, start, end) if interval == "30m" else None
    daily, minutes = restrict_market(daily, minutes, start, end, interval)
    if cutoff:
        daily, minutes = perturb_market(
            daily, minutes, parse_cutoff(cutoff), cheat_on_close=cheat_on_close
        )
    sessions = set(daily["date"].to_list())
    if minutes is not None:
        sessions.update(minutes["date"].dt.date().unique().to_list())
    write_calendar(root, calendar_path, sorted(sessions))
    return daily, minutes, calendar_path, stock_path


def prepare_local_market(
    directory: Path,
    scratch: Path,
    start: dt.date,
    end: dt.date,
    interval: str,
    cutoff: str = "",
    *,
    cheat_on_close: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame | None, Path, Path]:
    """Build one run's market from the *signed* local frames, byte for byte.

    The materialised directory is re-verified against its own recorded digest
    before anything is read, so a replay can only ever run on the exact content
    the gate signed.  Nothing is forward-filled, restricted or completed: the
    local store's real gaps are part of what was signed. A 30m run receives its
    closed minute frame and daily reference rows; a 1d or 1M run receives its
    signed daily frame.
    """
    from quantide.service.local_market_snapshot import (
        MARKET_FILES,
        read_materialized_market,
    )

    if interval not in {"1d", "30m", "1M"}:
        raise TunnelEnvironmentError(
            f"本地行情重放只接入了 1d/30m/1M；{interval} 的本地重放尚未接入，不能作为仿真依据"
        )
    frames = read_materialized_market(Path(directory))
    if frames.snapshot.interval != interval:
        raise TunnelEnvironmentError(
            f"签名行情周期为 {frames.snapshot.interval}，不能用于 {interval} 重放"
        )
    calendar_path = scratch / MARKET_FILES["calendar"]
    stock_path = scratch / MARKET_FILES["security_list"]
    frames.calendar.write_parquet(calendar_path)
    frames.security_list.write_parquet(stock_path)
    frames.daily_basic.write_parquet(scratch / MARKET_FILES["daily_basic"])
    frames.suspensions.write_parquet(scratch / MARKET_FILES["suspensions"])
    frames.index_weight.write_parquet(scratch / MARKET_FILES["index_weight"])
    daily = frames.daily
    minutes = frames.minute if interval == "30m" else None
    if interval == "30m" and minutes is None:
        raise TunnelEnvironmentError("签名行情缺少已收盘 30 分钟 bar，不能重放")
    if cutoff:
        daily, minutes = perturb_market(
            daily, minutes, parse_cutoff(cutoff), cheat_on_close=cheat_on_close
        )
    return daily, minutes, calendar_path, stock_path


def parse_cutoff(value: str | dt.date | dt.datetime) -> dt.date | dt.datetime:
    """Parse a date or native-precision bar cutoff from the request."""
    if isinstance(value, (dt.date, dt.datetime)):
        return value
    text = str(value or "").strip()
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return dt.datetime.fromisoformat(text)


def perturb_market(
    daily: pl.DataFrame,
    minutes: pl.DataFrame | None,
    cutoff: dt.date | dt.datetime,
    *,
    cheat_on_close: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame | None]:
    """Shock every bar strictly after ``cutoff``; the past stays bit-identical.

    An intraday (30m) cutoff shocks the daily *decision* fields of the cutoff
    day across every slot (including 15:00) because 30m strategies only read
    closed ``d-1`` daily bars (N-1).  The execution fields of the cutoff day
    (limits, adjustment and ST) always stay intact because they are known before
    the session opens.
    """
    del cheat_on_close
    if isinstance(cutoff, dt.datetime):
        shocked_daily = _perturb_intraday_daily(daily, cutoff)
        shocked_minutes = None if minutes is None else perturb_frame(minutes, cutoff)
        return shocked_daily, shocked_minutes
    shocked_daily = perturb_frame(daily, cutoff) if not daily.is_empty() else daily
    shocked_minutes = None if minutes is None else perturb_frame(minutes, cutoff)
    return shocked_daily, shocked_minutes


def _perturb_intraday_daily(frame: pl.DataFrame, cutoff: dt.datetime) -> pl.DataFrame:
    """Shock the daily factor inputs but keep that day's execution metadata.

    The close side and the open side move in opposite directions, so a daily
    factor that only reads their ratio (``close/open``) cannot survive the
    shock unchanged; a strategy peeking at the current session's daily bar
    intraday is therefore caught, not merely rescaled.
    """
    if frame.is_empty():
        return frame
    day = cutoff.date()
    decision_future = pl.col("date") >= pl.lit(day)
    execution_future = pl.col("date") > pl.lit(day)
    up_scale = pl.when(decision_future).then(pl.lit(FUTURE_PRICE_FACTOR)).otherwise(pl.lit(1.0))
    down_scale = (
        pl.when(decision_future).then(pl.lit(1.0 / FUTURE_PRICE_FACTOR)).otherwise(pl.lit(1.0))
    )
    execution_scale = (
        pl.when(execution_future).then(pl.lit(FUTURE_PRICE_FACTOR)).otherwise(pl.lit(1.0))
    )
    volume_scale = (
        pl.when(decision_future).then(pl.lit(FUTURE_VOLUME_FACTOR)).otherwise(pl.lit(1.0))
    )
    exprs = []
    if "open" in frame.columns:
        exprs.append((pl.col("open") * down_scale).alias("open"))
    if "low" in frame.columns:
        exprs.append((pl.col("low") * down_scale).alias("low"))
    exprs.extend(
        (pl.col(name) * up_scale).alias(name) for name in ("high", "close") if name in frame.columns
    )
    if "volume" in frame.columns:
        exprs.append((pl.col("volume") * volume_scale).alias("volume"))
    if "amount" in frame.columns:
        exprs.append((pl.col("amount") * volume_scale * up_scale).alias("amount"))
    exprs.extend(
        (pl.col(name) * execution_scale).alias(name)
        for name in ("up_limit", "down_limit", "adjust")
        if name in frame.columns
    )
    return frame.with_columns(exprs)


def perturb_frame(frame: pl.DataFrame, cutoff: dt.date | dt.datetime) -> pl.DataFrame:
    """Multiply prices (and volumes) for rows whose session is after ``cutoff``."""
    stamp = pl.col("date")
    if frame.schema["date"] == pl.Date:
        day = cutoff.date() if isinstance(cutoff, dt.datetime) else cutoff
        is_future = stamp > pl.lit(day)
    elif isinstance(cutoff, dt.datetime):
        is_future = stamp > pl.lit(cutoff.replace(tzinfo=None))
    else:
        is_future = stamp.dt.date() > pl.lit(cutoff)
    price_scale = pl.when(is_future).then(pl.lit(FUTURE_PRICE_FACTOR)).otherwise(pl.lit(1.0))
    volume_scale = pl.when(is_future).then(pl.lit(FUTURE_VOLUME_FACTOR)).otherwise(pl.lit(1.0))
    exprs = [
        (pl.col(name) * price_scale).alias(name)
        for name in ("open", "high", "low", "close", "up_limit", "down_limit", "adjust")
        if name in frame.columns
    ]
    if "volume" in frame.columns:
        exprs.append((pl.col("volume") * volume_scale).alias("volume"))
    if "amount" in frame.columns:
        exprs.append((pl.col("amount") * volume_scale * price_scale).alias("amount"))
    return frame.with_columns(exprs)
