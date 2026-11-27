"""Content signature of the local market a strategy replay reads.

This is the production-side counterpart of the committed sample fingerprint.  It
signs the tables a real backtest or paper replay reads from the local store for
one universe and one window — the warm-up history included — so the signature
changes when the content changes and does not change when only a file name or
timestamp does.

The daily snapshot signs the wide daily frame and its reference tables.  The
30m snapshot signs the same daily reference frame (limits, ST and adjustment are
read for every intraday fill) plus the closed 30-minute bars; :mod:`quantide
.service.local_minute_snapshot` performs the interval-specific validation and
adds the ``bars:30m`` table here.

Nothing is filled.  A duplicated key, a null, a non-positive price or
adjustment factor, a missing session inside the decision window, or a missing
required column makes the snapshot unusable, and the error names the defect.
Samples stay distinct: a local snapshot reports ``source == "local_store"`` and
a ``local-daily:`` / ``local-30m:`` digest, so it can never equal a ``sample:``
fingerprint.

The same frames are also materialised to a directory (:func:`write_local_market`)
so the engine replays *exactly* the bytes that were signed; the child process
re-reads them, re-derives the digest and refuses a run whose input moved.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

import numpy as np
import polars as pl

from quantide.core.bar_schema import STANDARD_BAR_COLUMNS, STANDARD_MINUTE_BAR_COLUMNS
from quantide.service.local_market_context import (
    LocalMarketIncomplete,
    LocalMarketSignInput,
    as_date,
    read_local_store_source,
    sign_input_from_store,
)
from quantide.service.local_market_rules import (
    INDEX_WEIGHT_COLUMNS,
    SUSPENSION_COLUMNS,
    basic_rows,
    covered_daily_universe,
    empty_index_weight,
    empty_suspensions,
    extract_row_suspension_flags,
    extract_suspensions,
    require_daily_complete,
    security_rows,
    slice_index_weight,
    suspension_key_set,
    typed_minute_bars,
    validate_daily_rows,
)

SNAPSHOT_SCHEMA = "local-daily-v1"
SNAPSHOT_SCHEMA_30M = "local-30m-v1"
SNAPSHOT_SCHEMA_MONTHLY = "local-monthly-v1"
LOCAL_SOURCE = "local_store"
DIGEST_PREFIX = "local-daily:"
MINUTE_DIGEST_PREFIX = "local-30m:"
MONTHLY_DIGEST_PREFIX = "local-monthly:"
#: Every local verdict carries one of these prefixes; sample evidence never does.
LOCAL_DIGEST_PREFIXES: tuple[str, ...] = (
    DIGEST_PREFIX,
    MINUTE_DIGEST_PREFIX,
    MONTHLY_DIGEST_PREFIX,
)
#: The wide daily frame: OHLCV plus the columns the broker reads for fills.
DAILY_COLUMNS: tuple[str, ...] = tuple(STANDARD_BAR_COLUMNS)
#: The raw 30-minute frame; adjustment/limits/ST are joined from the daily frame.
MINUTE_COLUMNS: tuple[str, ...] = tuple(STANDARD_MINUTE_BAR_COLUMNS)
_FLOAT_COLUMNS: tuple[str, ...] = tuple(
    name for name in DAILY_COLUMNS if name not in {"date", "asset", "is_st"}
)
_MINUTE_FLOAT_COLUMNS: tuple[str, ...] = tuple(
    name for name in MINUTE_COLUMNS if name not in {"date", "asset"}
)
SECURITY_COLUMNS: tuple[str, ...] = ("asset", "name", "list_date", "delist_date")
BASIC_COLUMNS: tuple[str, ...] = ("date", "asset", "total_mv", "circ_mv")
#: File names inside a materialised market directory.
MARKET_FILES: dict[str, str] = {
    "daily": "daily.parquet",
    "minute30": "minute30.parquet",
    "calendar": "calendar.parquet",
    "security_list": "security_list.parquet",
    "daily_basic": "daily_basic.parquet",
    "suspensions": "suspensions.parquet",
    "index_weight": "index_weight.parquet",
}
SNAPSHOT_FILE = "snapshot.json"


def is_local_digest(value: str) -> bool:
    """Return whether ``value`` is a local-market digest, never sample evidence."""
    return str(value or "").startswith(LOCAL_DIGEST_PREFIXES)


class DailyBarReader(Protocol):
    def get(
        self,
        assets: list[str] | str | None = None,
        start: dt.date | None = None,
        end: dt.date | None = None,
        cols: list[str] | None = None,
        eager_mode: bool = True,
    ) -> pl.DataFrame: ...


@dataclass(frozen=True)
class LocalTable:
    """One signed table; ``present`` distinguishes an empty store from a lost one."""

    name: str
    present: bool
    rows: int
    digest: str


@dataclass(frozen=True)
class _SnapshotInput:
    """Typed source frames and scope needed to derive one content signature."""

    universe: tuple[str, ...]
    history_start: dt.date
    window_start: dt.date
    end: dt.date
    dates: tuple[dt.date, ...]
    daily: pl.DataFrame
    calendar: pl.DataFrame | None = None
    security: pl.DataFrame | None = None
    basic: pl.DataFrame | None = None
    warmup_sessions: int = 0
    excluded_assets: int = 0
    interval: str = "1d"
    minute: pl.DataFrame | None = None
    slots: tuple[str, ...] = ()
    suspensions: pl.DataFrame | None = None
    index_weight: pl.DataFrame | None = None


@dataclass(frozen=True)
class _FramesInput:
    """Source selection shared by daily and monthly snapshot frame assembly."""

    typed: pl.DataFrame
    scoped: pl.DataFrame
    universe: tuple[str, ...]
    history_start: dt.date
    window_start: dt.date
    end: dt.date
    warmup_sessions: int
    security_list: pl.DataFrame | None
    daily_basic: pl.DataFrame | None
    interval: str = "1d"
    calendar_days: Sequence[dt.date] | None = None
    suspensions: pl.DataFrame | None = None
    index_weight: pl.DataFrame | None = None


@dataclass(frozen=True)
class LocalDailySnapshot:
    source: str
    schema: str
    assets: tuple[str, ...]
    history_start: dt.date
    window_start: dt.date
    end: dt.date
    sessions: int
    rows: int
    digest: str
    session_dates: tuple[dt.date, ...] = ()
    warmup_sessions: int = 0
    excluded_assets: int = 0
    tables: tuple[LocalTable, ...] = field(default_factory=tuple)
    #: Signed interval: daily, closed 30m bars, or monthly decisions over daily bars.
    interval: str = "1d"
    minute_rows: int = 0
    #: ISO bar timestamps of the signed decision window (30m only).
    slots: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "source": self.source,
            "schema": self.schema,
            "assets": list(self.assets),
            "history_start": self.history_start.isoformat(),
            "window_start": self.window_start.isoformat(),
            "end": self.end.isoformat(),
            "sessions": self.sessions,
            "session_dates": [value.isoformat() for value in self.session_dates],
            "rows": self.rows,
            "digest": self.digest,
            "warmup_sessions": self.warmup_sessions,
            "excluded_assets": self.excluded_assets,
            "tables": [
                {
                    "name": item.name,
                    "present": item.present,
                    "rows": item.rows,
                    "digest": item.digest,
                }
                for item in self.tables
            ],
        }
        # A daily snapshot keeps its historical header byte for byte.
        if self.interval != "1d":
            payload["interval"] = self.interval
        if self.interval == "30m":
            payload["minute_rows"] = self.minute_rows
            payload["slots"] = list(self.slots)
        return payload


@dataclass(frozen=True)
class LocalMarketFrames:
    """The signed frames a replay is materialised from."""

    snapshot: LocalDailySnapshot
    daily: pl.DataFrame
    calendar: pl.DataFrame
    security_list: pl.DataFrame
    daily_basic: pl.DataFrame
    #: Closed 30-minute bars for a ``30m`` snapshot; ``None`` for ``1d``.
    minute: pl.DataFrame | None = None
    suspensions: pl.DataFrame = field(default_factory=empty_suspensions)
    index_weight: pl.DataFrame = field(default_factory=empty_index_weight)


# ------------------------------------------------------------------ calendars


def trading_sessions(calendar_obj: Any, window_start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    """Return the local calendar's open sessions inside ``[window_start, end]``."""
    frames = getattr(calendar_obj, "day_frames", None)
    if frames is None:
        raise LocalMarketIncomplete("交易日历未加载，无法确定本地行情区间")
    days = [
        value
        for value in frames.to_pylist()
        if isinstance(value, dt.date) and window_start <= value <= end
    ]
    return tuple(sorted(set(days)))


def shift_sessions(calendar_obj: Any, start: dt.date, offset: int) -> dt.date:
    """Return ``start`` shifted by ``offset`` trading sessions on the local calendar."""
    if offset == 0:
        return start
    try:
        return cast(dt.date, calendar_obj.day_shift(start, offset))
    except Exception as exc:  # the calendar does not reach that far back
        raise LocalMarketIncomplete(
            f"交易日历无法回溯 {abs(offset)} 个交易日到 {start.isoformat()} 之前：{exc}"
        ) from exc


# ---------------------------------------------------------------- signing core


def sign_local_daily(
    frame: pl.DataFrame,
    *,
    assets: Sequence[str] | None,
    window_start: dt.date,
    end: dt.date,
    sessions: Sequence[dt.date],
    history_start: dt.date | None = None,
    warmup_sessions: int = 0,
    security_list: pl.DataFrame | None = None,
    daily_basic: pl.DataFrame | None = None,
) -> LocalMarketFrames:
    """Sign exactly the daily bytes a 1d replay reads, warm-up included."""
    return _sign_daily(
        LocalMarketSignInput(
            daily=frame,
            assets=assets,
            window_start=window_start,
            end=end,
            sessions=sessions,
            history_start=history_start,
            warmup_sessions=warmup_sessions,
            security_list=security_list,
            daily_basic=daily_basic,
        )
    )


def _prepare_daily_scope(
    source: LocalMarketSignInput,
    expected: tuple[dt.date, ...],
    hist_start: dt.date,
    *,
    aux_window_only: bool = False,
) -> tuple[
    pl.DataFrame, pl.DataFrame, tuple[str, ...], set[tuple[dt.date, str]], set[tuple[dt.date, str]]
]:
    flagged = extract_row_suspension_flags(source.daily)
    explicit_susp = suspension_key_set(source.suspensions)
    typed = _typed(source.daily).filter(
        (pl.col("date") >= hist_start) & (pl.col("date") <= source.end)
    )
    universe = _signed_universe(
        source.assets,
        typed,
        expected,
        security_list=source.security_list,
        explicit_suspensions=explicit_susp,
        flagged=flagged,
        aux_window_only=aux_window_only,
    )
    scoped = typed.filter(pl.col("asset").is_in(list(universe))).sort(["asset", "date"])
    return typed, scoped, universe, flagged, explicit_susp


def _complete_and_build_daily_frames(
    source: LocalMarketSignInput,
    typed: pl.DataFrame,
    scoped: pl.DataFrame,
    universe: tuple[str, ...],
    expected_complete: tuple[dt.date, ...],
    hist_start: dt.date,
    flagged: set[tuple[dt.date, str]],
    explicit_susp: set[tuple[dt.date, str]],
    *,
    interval: str = "1d",
    calendar_days: Sequence[dt.date] | None = None,
) -> LocalMarketFrames:
    _require_complete(
        scoped,
        universe,
        expected_complete,
        security_list=source.security_list,
        explicit_suspensions=explicit_susp,
        flagged=flagged,
    )
    return _frames_from(
        _FramesInput(
            typed=typed,
            scoped=scoped,
            universe=universe,
            history_start=hist_start,
            window_start=source.window_start,
            end=source.end,
            warmup_sessions=source.warmup_sessions,
            security_list=source.security_list,
            daily_basic=source.daily_basic,
            interval=interval,
            calendar_days=calendar_days,
            suspensions=extract_suspensions(
                scoped,
                source.suspensions,
                hist_start,
                source.end,
                universe=universe,
                flagged=flagged,
            ),
            index_weight=slice_index_weight(
                source.index_weight,
                history_start=hist_start,
                window_start=source.window_start,
                end=source.end,
                index_codes=source.index_codes,
                required=source.require_index_weight,
            ),
        )
    )


def _sign_daily(source: LocalMarketSignInput) -> LocalMarketFrames:
    expected = _expected_window(
        tuple(sorted(set(source.sessions))), source.window_start, source.end
    )
    hist_start = source.history_start or source.window_start
    typed, scoped, universe, flagged, explicit_susp = _prepare_daily_scope(
        source, expected, hist_start
    )
    _require_well_formed(scoped, expected, flagged=flagged, explicit_suspensions=explicit_susp)
    return _complete_and_build_daily_frames(
        source,
        typed,
        scoped,
        universe,
        expected,
        hist_start,
        flagged,
        explicit_susp,
        calendar_days=source.calendar_days,
    )


def _signed_universe(
    assets: Sequence[str] | None,
    typed: pl.DataFrame,
    expected: tuple[dt.date, ...],
    *,
    security_list: pl.DataFrame | None = None,
    explicit_suspensions: Collection[tuple[dt.date, str]] = (),
    flagged: Collection[tuple[dt.date, str]] = (),
    aux_window_only: bool = False,
) -> tuple[str, ...]:
    """Return the declared universe, or names covering their active, non-suspended days."""
    universe = (
        tuple(sorted(set(assets)))
        if assets is not None
        else _covered_universe(
            typed,
            expected,
            security_list=security_list,
            explicit_suspensions=explicit_suspensions,
            flagged=flagged,
            aux_window_only=aux_window_only,
        )
    )
    if not universe:
        raise LocalMarketIncomplete("本地日线在签名区间内没有任何完整覆盖的标的")
    return universe


def _frames_from(source: _FramesInput) -> LocalMarketFrames:
    """Build the signed snapshot and the replay frames for one validated universe."""
    security = _security_rows(source.security_list, source.universe)
    basic = _basic_rows(source.daily_basic, source.universe, source.history_start, source.end)
    suspensions = source.suspensions if source.suspensions is not None else empty_suspensions()
    index_weight = source.index_weight if source.index_weight is not None else empty_index_weight()
    signed_dates = tuple(sorted(set(source.scoped["date"].to_list())))
    calendar = (
        _calendar_frame(source.calendar_days)
        if source.calendar_days is not None
        else _calendar_frame(signed_dates)
    )
    window_assets = {
        str(a)
        for a in source.typed.filter(pl.col("date") >= source.window_start)["asset"]
        .unique()
        .to_list()
    }
    snapshot = _snapshot(
        _SnapshotInput(
            universe=source.universe,
            history_start=source.history_start,
            window_start=source.window_start,
            end=source.end,
            dates=signed_dates,
            daily=source.scoped,
            security=security,
            basic=basic,
            warmup_sessions=source.warmup_sessions,
            excluded_assets=len(window_assets - set(source.universe)),
            interval=source.interval,
            calendar=calendar if source.interval != "1d" else None,
            suspensions=suspensions,
            index_weight=index_weight,
        )
    )
    return LocalMarketFrames(
        snapshot=snapshot,
        daily=source.scoped,
        calendar=calendar,
        security_list=security,
        daily_basic=basic,
        suspensions=suspensions,
        index_weight=index_weight,
    )


def _calendar_frame(days: Sequence[dt.date]) -> pl.DataFrame:
    return pl.DataFrame({"date": sorted(set(days))}, schema={"date": pl.Date}).with_columns(
        pl.lit(1, dtype=pl.Int64).alias("is_open")
    )


def read_local_daily_snapshot(
    reader: DailyBarReader,
    *,
    assets: Sequence[str],
    window_start: dt.date,
    end: dt.date,
    sessions: Sequence[dt.date],
    warmup_sessions: int = 0,
) -> LocalDailySnapshot:
    """Read one explicit universe's local bars and sign exactly what was read."""
    window = tuple(sorted(set(sessions)))
    _expected_window(window, window_start, end)
    universe = tuple(sorted(set(assets)))
    if not universe:
        raise LocalMarketIncomplete("证券池为空，无法签名本地日线")
    start = shift_window(reader, window_start, warmup_sessions)
    frame = reader.get(None, start, end)
    flagged = extract_row_suspension_flags(frame)
    typed = _typed(frame).filter(pl.col("asset").is_in(list(universe)))
    _require_well_formed(typed, window, flagged=flagged)
    _require_complete(typed, universe, window, flagged=flagged)
    suspensions_df = extract_suspensions(
        typed, None, start or window_start, end, universe=universe, flagged=flagged
    )
    return _snapshot(
        _SnapshotInput(
            universe=universe,
            history_start=start or window_start,
            window_start=window_start,
            end=end,
            dates=tuple(sorted(set(typed["date"].to_list()))),
            daily=typed.sort(["asset", "date"]),
            warmup_sessions=int(warmup_sessions),
            suspensions=suspensions_df,
            index_weight=empty_index_weight(),
        )
    )


def shift_window(
    reader: DailyBarReader, window_start: dt.date, warmup_sessions: int
) -> dt.date | None:
    """Best-effort warm-up start; ``None`` means "read from the earliest session"."""
    if warmup_sessions <= 0:
        return window_start
    calendar_obj = getattr(reader, "_calendar", None)
    if calendar_obj is None:
        return None
    try:
        return shift_sessions(calendar_obj, window_start, -warmup_sessions)
    except LocalMarketIncomplete:
        return None


# ------------------------------------------------------------- local store I/O


def read_local_store_market(
    data_home: str | Path,
    *,
    assets: Sequence[str] | None,
    start: dt.date,
    end: dt.date,
    warmup_sessions: int = 0,
    interval: str = "1d",
    require_index_weight: bool = False,
    index_codes: Sequence[str] | None = None,
) -> LocalMarketFrames:
    """Read the configured local store and sign the market this run may read.

    The store is opened read-only and without touching the process-wide data
    singletons, so a gate lookup never disturbs a running application.  Warm-up
    is clamped to the sessions the calendar actually has; the clamped count is
    part of the signed header, never invented.
    """
    if interval == "1M":
        from quantide.service.local_monthly_snapshot import read_local_store_monthly_market

        return read_local_store_monthly_market(
            data_home,
            assets=assets,
            start=start,
            end=end,
            warmup_sessions=warmup_sessions,
            require_index_weight=require_index_weight,
            index_codes=index_codes,
        )
    if interval != "1d":
        raise LocalMarketIncomplete(f"日线快照不支持 {interval} 周期")
    source = read_local_store_source(data_home, start, end, warmup_sessions)
    _require_declared_warmup(source.context.history, warmup_sessions)
    _require_pre_window_bars(
        source.daily, start=start, assets=assets, warmup_sessions=warmup_sessions
    )
    history_start = source.context.history[0] if source.context.history else start
    return _sign_daily(
        sign_input_from_store(
            source,
            assets=assets,
            start=start,
            end=end,
            warmup_sessions=min(len(source.context.history), max(0, warmup_sessions)),
            calendar_days=tuple(
                day for day in source.context.open_days if history_start <= day <= end
            ),
            require_index_weight=require_index_weight,
            index_codes=index_codes,
        )
    )


def _require_declared_warmup(history: Sequence[dt.date], declared: int) -> None:
    """Refuse any store whose pre-window history is shorter than declared (N-11)."""
    available = len(history)
    if declared > 0 and available < declared:
        raise LocalMarketIncomplete(
            f"本地预热历史不足：策略声明 {declared} 个交易日，本地仅有 {available} 个；"
            "请补齐预热区间后重新检验"
        )


def _require_pre_window_bars(
    frame: pl.DataFrame,
    *,
    start: dt.date,
    assets: Sequence[str] | None,
    warmup_sessions: int,
    is_datetime: bool = False,
) -> None:
    """Verify actual bar rows (not just calendar rows) cover the declared warm-up (N-11)."""
    if warmup_sessions <= 0:
        return
    if frame.is_empty():
        actual = 0
    else:
        date_expr = pl.col("date").dt.date() if is_datetime else pl.col("date").cast(pl.Date)
        scoped = frame.filter(date_expr < start)
        if assets:
            scoped = scoped.filter(pl.col("asset").is_in(list(assets)))
        actual = (
            int(scoped.select(date_expr.n_unique()).item() or 0) if not scoped.is_empty() else 0
        )
    if actual < warmup_sessions:
        raise LocalMarketIncomplete(
            f"本地预热历史不足：策略声明 {warmup_sessions} 个交易日，本地仅有 {actual} 个；"
            "请补齐预热区间后重新检验"
        )


# ------------------------------------------------------------- materialisation


def write_local_market(frames: LocalMarketFrames, directory: Path) -> Path:
    """Write the exact signed frames so a child process can replay those bytes."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    frames.daily.select(DAILY_COLUMNS).sort(["asset", "date"]).write_parquet(
        directory / MARKET_FILES["daily"]
    )
    if frames.minute is not None:
        frames.minute.select(MINUTE_COLUMNS).sort(["asset", "date"]).write_parquet(
            directory / MARKET_FILES["minute30"]
        )
    frames.calendar.select(["date", "is_open"]).sort("date").write_parquet(
        directory / MARKET_FILES["calendar"]
    )
    frames.security_list.write_parquet(directory / MARKET_FILES["security_list"])
    frames.daily_basic.write_parquet(directory / MARKET_FILES["daily_basic"])
    frames.suspensions.select(SUSPENSION_COLUMNS).sort(["asset", "date"]).write_parquet(
        directory / MARKET_FILES["suspensions"]
    )
    frames.index_weight.select(INDEX_WEIGHT_COLUMNS).sort(
        ["index_code", "date", "con_code"]
    ).write_parquet(directory / MARKET_FILES["index_weight"])
    (directory / SNAPSHOT_FILE).write_text(
        json.dumps(frames.snapshot.as_dict(), sort_keys=True, ensure_ascii=False),
        encoding="utf-8",
    )
    return directory


def _required_market_files(interval: str) -> tuple[str, ...]:
    names = ["daily", "calendar", "security_list", "daily_basic", "suspensions", "index_weight"]
    if interval == "30m":
        names.append("minute30")
    return tuple(MARKET_FILES[name] for name in names) + (SNAPSHOT_FILE,)


def read_materialized_market(directory: Path) -> LocalMarketFrames:
    """Read a materialised market back and re-derive its signature."""
    directory = Path(directory)
    header_path = directory / SNAPSHOT_FILE
    if not header_path.exists():
        raise LocalMarketIncomplete(f"本地行情副本缺少文件：{SNAPSHOT_FILE}")
    header = json.loads(header_path.read_text(encoding="utf-8"))
    interval = str(header.get("interval") or "1d")
    if interval not in {"1d", "30m", "1M"}:
        raise LocalMarketIncomplete(f"本地行情副本声明了不支持的周期：{interval}")
    missing = [name for name in _required_market_files(interval) if not (directory / name).exists()]
    if missing:
        raise LocalMarketIncomplete(f"本地行情副本缺少文件：{', '.join(missing)}")
    daily = _typed(pl.read_parquet(directory / MARKET_FILES["daily"]))
    security = pl.read_parquet(directory / MARKET_FILES["security_list"])
    calendar = pl.read_parquet(directory / MARKET_FILES["calendar"])
    basic = pl.read_parquet(directory / MARKET_FILES["daily_basic"])
    suspensions = pl.read_parquet(directory / MARKET_FILES["suspensions"])
    index_weight = pl.read_parquet(directory / MARKET_FILES["index_weight"])
    minute = (
        _typed_minute(pl.read_parquet(directory / MARKET_FILES["minute30"]))
        if interval == "30m"
        else None
    )
    universe = tuple(str(asset) for asset in header.get("assets") or ())
    dates = tuple(as_date(day) for day in header.get("session_dates") or ())
    if not universe or not dates:
        raise LocalMarketIncomplete("本地行情副本的快照头缺少标的或交易日")
    snapshot = _snapshot(
        _SnapshotInput(
            universe=universe,
            history_start=as_date(header["history_start"]),
            window_start=as_date(header["window_start"]),
            end=as_date(header["end"]),
            dates=dates,
            daily=daily,
            security=security,
            basic=basic,
            calendar=calendar,
            warmup_sessions=int(header.get("warmup_sessions") or 0),
            excluded_assets=int(header.get("excluded_assets") or 0),
            interval=interval,
            minute=minute,
            slots=tuple(str(value) for value in header.get("slots") or ()),
            suspensions=suspensions,
            index_weight=index_weight,
        )
    )
    if snapshot.digest != header.get("digest"):
        raise LocalMarketIncomplete(
            f"本地行情副本内容与签名不符：{snapshot.digest} != {header.get('digest')}"
        )
    return LocalMarketFrames(
        snapshot=snapshot,
        daily=daily,
        calendar=calendar,
        security_list=security,
        daily_basic=basic,
        minute=minute,
        suspensions=suspensions,
        index_weight=index_weight,
    )


def materialized_sessions(directory: Path, start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    """Return the signed sessions of a materialised market inside ``[start, end]``."""
    calendar = pl.read_parquet(Path(directory) / MARKET_FILES["calendar"])
    days = (as_date(value) for value in calendar["date"])
    return tuple(sorted(day for day in days if start <= day <= end))


def materialized_slots(directory: Path, start: dt.date, end: dt.date) -> tuple[dt.datetime, ...]:
    """Return the signed closed 30m bar timestamps inside ``[start, end]``."""
    path = Path(directory) / SNAPSHOT_FILE
    if not path.exists():
        return ()
    header = json.loads(path.read_text(encoding="utf-8"))
    values: list[dt.datetime] = []
    for raw in header.get("slots") or ():
        try:
            moment = dt.datetime.fromisoformat(str(raw))
        except ValueError:
            continue
        if start <= moment.date() <= end:
            values.append(moment.replace(tzinfo=None))
    return tuple(sorted(set(values)))


def materialized_month_ends(directory: Path, start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    """Return actual signed trading-month ends inside the replay window."""
    calendar = pl.read_parquet(Path(directory) / MARKET_FILES["calendar"])
    sessions = tuple(sorted({as_date(value) for value in calendar["date"]}))
    month_last: dict[tuple[int, int], dt.date] = {}
    for day in sessions:
        month_last[(day.year, day.month)] = day
    return tuple(day for day in month_last.values() if start <= day <= end)


# ------------------------------------------------------------------ validation


def _expected_window(
    sessions: tuple[dt.date, ...], window_start: dt.date, end: dt.date
) -> tuple[dt.date, ...]:
    if not sessions:
        raise LocalMarketIncomplete("交易日历为空，无法签名本地日线")
    if window_start > end:
        raise LocalMarketIncomplete("区间倒置，无法签名本地日线")
    if sessions[0] < window_start or sessions[-1] > end:
        raise LocalMarketIncomplete("交易日超出签名区间")
    return sessions


def _typed(frame: pl.DataFrame | None) -> pl.DataFrame:
    if frame is None or frame.is_empty():
        raise LocalMarketIncomplete("本地日线在签名区间内没有任何行情")
    missing = [name for name in DAILY_COLUMNS if name not in frame.columns]
    if missing:
        raise LocalMarketIncomplete(f"本地日线缺少必需列：{', '.join(missing)}")
    try:
        return frame.select(DAILY_COLUMNS).with_columns(
            pl.col("date").cast(pl.Date),
            pl.col("asset").cast(pl.Utf8),
            *(pl.col(name).cast(pl.Float64) for name in _FLOAT_COLUMNS),
            pl.col("is_st").cast(pl.Boolean),
        )
    except pl.exceptions.PolarsError as exc:
        raise LocalMarketIncomplete(f"本地日线列类型不可解析：{exc}") from exc


def _typed_minute(frame: pl.DataFrame | None) -> pl.DataFrame:
    return typed_minute_bars(frame, MINUTE_COLUMNS, _MINUTE_FLOAT_COLUMNS)


def _covered_universe(
    frame: pl.DataFrame, expected: tuple[dt.date, ...], **kwargs: Any
) -> tuple[str, ...]:
    return covered_daily_universe(frame, expected, DAILY_COLUMNS, **kwargs)


def _require_well_formed(frame: pl.DataFrame, expected: tuple[dt.date, ...], **kwargs: Any) -> None:
    validate_daily_rows(frame, expected, DAILY_COLUMNS, **kwargs)


def _require_complete(
    frame: pl.DataFrame, universe: tuple[str, ...], expected: tuple[dt.date, ...], **kwargs: Any
) -> None:
    require_daily_complete(frame, universe, expected, **kwargs)


def _security_rows(frame: pl.DataFrame | None, universe: tuple[str, ...]) -> pl.DataFrame:
    return security_rows(frame, universe, SECURITY_COLUMNS)


def _basic_rows(
    frame: pl.DataFrame | None, universe: tuple[str, ...], start: dt.date, end: dt.date
) -> pl.DataFrame:
    return basic_rows(frame, universe, start, end, BASIC_COLUMNS)


# ---------------------------------------------------------------------- digest


def _snapshot(source: _SnapshotInput) -> LocalDailySnapshot:
    tables: tuple[LocalTable, ...] = (
        _table("bars:1d", source.daily, DAILY_COLUMNS),
        _table("security_list", source.security, SECURITY_COLUMNS),
        _table("daily_basic", source.basic, BASIC_COLUMNS),
        _table("suspensions", source.suspensions, SUSPENSION_COLUMNS),
        _table("index_weight", source.index_weight, INDEX_WEIGHT_COLUMNS),
    )
    if source.interval == "30m":
        tables = (
            *tables,
            _table("bars:30m", source.minute, MINUTE_COLUMNS),
            _table("calendar", source.calendar, ("date", "is_open")),
        )
    elif source.interval == "1M":
        tables = (*tables, _table("calendar", source.calendar, ("date", "is_open")))
    header: dict[str, Any] = {
        "schema": SNAPSHOT_SCHEMA,
        "columns": list(DAILY_COLUMNS),
        "assets": list(source.universe),
        "history_start": source.history_start.isoformat(),
        "window_start": source.window_start.isoformat(),
        "end": source.end.isoformat(),
        "sessions": [value.isoformat() for value in source.dates],
        "warmup_sessions": int(source.warmup_sessions),
        "excluded_assets": int(source.excluded_assets),
        "tables": [
            {"name": item.name, "present": item.present, "rows": item.rows, "digest": item.digest}
            for item in tables
        ],
    }
    if source.interval == "30m":
        header["schema"] = SNAPSHOT_SCHEMA_30M
        header["interval"] = "30m"
        header["minute_columns"] = list(MINUTE_COLUMNS)
        header["slots"] = list(source.slots)
        header["minute_rows"] = 0 if source.minute is None else source.minute.height
    elif source.interval == "1M":
        header["schema"] = SNAPSHOT_SCHEMA_MONTHLY
        header["interval"] = "1M"
    encoded = json.dumps(header, sort_keys=True, ensure_ascii=False).encode("utf-8")
    digest = {
        "1d": DIGEST_PREFIX,
        "30m": MINUTE_DIGEST_PREFIX,
        "1M": MONTHLY_DIGEST_PREFIX,
    }[source.interval]
    schema = {
        "1d": SNAPSHOT_SCHEMA,
        "30m": SNAPSHOT_SCHEMA_30M,
        "1M": SNAPSHOT_SCHEMA_MONTHLY,
    }[source.interval]
    return LocalDailySnapshot(
        source=LOCAL_SOURCE,
        schema=schema,
        assets=source.universe,
        history_start=source.history_start,
        window_start=source.window_start,
        end=source.end,
        sessions=len(source.dates),
        rows=source.daily.height,
        digest=digest + hashlib.sha256(encoded).hexdigest(),
        session_dates=source.dates,
        warmup_sessions=int(source.warmup_sessions),
        excluded_assets=int(source.excluded_assets),
        tables=tables,
        interval=source.interval,
        minute_rows=0 if source.minute is None else source.minute.height,
        slots=source.slots,
    )


def _table(name: str, frame: pl.DataFrame | None, columns: Iterable[str]) -> LocalTable:
    if frame is None or frame.is_empty():
        return LocalTable(name=name, present=False, rows=0, digest="absent")
    ordered = [column for column in columns if column in frame.columns]
    hashed = frame.select(ordered)
    sort_columns = [column for column in ("asset", "date") if column in ordered]
    if sort_columns:
        hashed = hashed.sort(sort_columns)
    payload = np.ascontiguousarray(hashed.hash_rows(seed=0).to_numpy()).tobytes()
    return LocalTable(
        name=name,
        present=True,
        rows=frame.height,
        digest=hashlib.sha256(payload).hexdigest(),
    )


__all__ = [
    "BASIC_COLUMNS",
    "DAILY_COLUMNS",
    "DIGEST_PREFIX",
    "LOCAL_DIGEST_PREFIXES",
    "LOCAL_SOURCE",
    "MARKET_FILES",
    "MINUTE_COLUMNS",
    "MINUTE_DIGEST_PREFIX",
    "MONTHLY_DIGEST_PREFIX",
    "SECURITY_COLUMNS",
    "SNAPSHOT_FILE",
    "SNAPSHOT_SCHEMA",
    "SNAPSHOT_SCHEMA_30M",
    "SNAPSHOT_SCHEMA_MONTHLY",
    "DailyBarReader",
    "LocalDailySnapshot",
    "LocalMarketFrames",
    "LocalMarketIncomplete",
    "LocalTable",
    "as_date",
    "is_local_digest",
    "materialized_month_ends",
    "materialized_sessions",
    "materialized_slots",
    "read_local_daily_snapshot",
    "read_local_store_market",
    "read_materialized_market",
    "shift_sessions",
    "shift_window",
    "sign_local_daily",
    "trading_sessions",
    "write_local_market",
]
