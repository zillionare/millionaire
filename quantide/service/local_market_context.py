"""Read-only calendar/range context shared by local daily and interval snapshots."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl


class LocalMarketIncomplete(RuntimeError):
    """The local store cannot serve a complete, signable snapshot for this request."""


@dataclass(frozen=True)
class LocalStoreContext:
    """Real local paths and sessions selected for one market interval/window."""

    data: Path
    daily_path: Path
    open_days: tuple[dt.date, ...]
    window: tuple[dt.date, ...]
    history: tuple[dt.date, ...]


@dataclass(frozen=True)
class LocalMarketSignInput:
    """Common scoped source input for interval-specific daily/minute signing."""

    daily: pl.DataFrame
    minute: pl.DataFrame | None
    assets: Sequence[str] | None
    window_start: dt.date
    end: dt.date
    sessions: Sequence[dt.date]
    history_start: dt.date | None
    warmup_sessions: int
    security_list: pl.DataFrame | None
    daily_basic: pl.DataFrame | None
    calendar_days: Sequence[dt.date] | None


def as_date(value: Any) -> dt.date:
    """Normalize a Polars/Python date value without changing its trading day."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return dt.date.fromisoformat(str(value)[:10])


def read_local_store_context(
    data_home: str | Path,
    start: dt.date,
    end: dt.date,
    warmup_sessions: int,
) -> LocalStoreContext:
    """Read the configured calendar and select real sessions plus warm-up."""
    data = Path(data_home) / "data"
    calendar_path = data / "calendar.parquet"
    daily_path = data / "bars" / "daily"
    if not calendar_path.exists():
        raise LocalMarketIncomplete(f"本地交易日历不存在：{calendar_path}")
    if not daily_path.exists():
        raise LocalMarketIncomplete(f"本地日线目录不存在：{daily_path}")
    open_days = _open_days(pl.read_parquet(calendar_path))
    window, history = _sessions_with_warmup(open_days, start, end, warmup_sessions)
    return LocalStoreContext(data, daily_path, open_days, window, history)


@dataclass(frozen=True)
class LocalStoreSource:
    """Frames and session scope read once from the configured local store."""

    context: LocalStoreContext
    daily: pl.DataFrame
    security_list: pl.DataFrame | None
    daily_basic: pl.DataFrame | None

    @property
    def history_start(self) -> dt.date:
        return self.context.history[0] if self.context.history else self.context.window[0]


def read_local_store_source(
    data_home: str | Path,
    start: dt.date,
    end: dt.date,
    warmup_sessions: int,
) -> LocalStoreSource:
    """Read the daily frame and auxiliary tables for one signed store window."""
    context = read_local_store_context(data_home, start, end, warmup_sessions)
    history_start = context.history[0] if context.history else context.window[0]
    return LocalStoreSource(
        context=context,
        daily=read_bars(context.daily_path, history_start, end),
        security_list=optional_parquet(context.data / "stock_list.parquet"),
        daily_basic=optional_parquet(context.data / "daily_basic.parquet"),
    )


def read_bars(bars_path: Path, start: dt.date, end: dt.date) -> pl.DataFrame:
    """Read a bounded slice of the daily parquet partitions."""
    files = sorted(str(path) for path in bars_path.rglob("*.parquet")) if bars_path.is_dir() else []
    if not files:
        if bars_path.is_file():
            files = [str(bars_path)]
        else:
            raise LocalMarketIncomplete(f"本地日线目录下没有 parquet 文件：{bars_path}")
    frame = pl.scan_parquet(files).filter(
        (pl.col("date") >= pl.lit(start)) & (pl.col("date") <= pl.lit(end))
    )
    return frame.collect()


def optional_parquet(path: Path) -> pl.DataFrame | None:
    """Read an optional local table, refusing an unreadable existing file."""
    if not path.exists():
        return None
    try:
        return pl.read_parquet(path)
    except pl.exceptions.PolarsError as exc:
        raise LocalMarketIncomplete(f"本地表 {path.name} 不可读取：{exc}") from exc


def _open_days(frame: pl.DataFrame) -> tuple[dt.date, ...]:
    if "date" not in frame.columns or "is_open" not in frame.columns:
        raise LocalMarketIncomplete("本地交易日历缺少 date/is_open 列")
    days = [
        as_date(day)
        for day, is_open in zip(frame["date"].to_list(), frame["is_open"].to_list(), strict=True)
        if bool(is_open)
    ]
    return tuple(sorted(set(days)))


def _sessions_with_warmup(
    open_days: tuple[dt.date, ...],
    start: dt.date,
    end: dt.date,
    warmup_sessions: int,
) -> tuple[tuple[dt.date, ...], tuple[dt.date, ...]]:
    window = tuple(day for day in open_days if start <= day <= end)
    if not window:
        raise LocalMarketIncomplete(
            f"本地日历在 {start.isoformat()}~{end.isoformat()} 内没有交易日"
        )
    history = tuple(day for day in open_days if day < start)[-max(0, warmup_sessions) :]
    return window, history


def compose_sign_input(
    daily: pl.DataFrame,
    minute: pl.DataFrame | None,
    assets: Sequence[str] | None,
    window_start: dt.date,
    end: dt.date,
    sessions: Sequence[dt.date],
    history_start: dt.date | None,
    warmup_sessions: int,
    security_list: pl.DataFrame | None,
    daily_basic: pl.DataFrame | None,
    calendar_days: Sequence[dt.date] | None,
) -> LocalMarketSignInput:
    """Construct the one signing input used by every interval reader."""
    return LocalMarketSignInput(
        daily=daily,
        minute=minute,
        assets=assets,
        window_start=window_start,
        end=end,
        sessions=sessions,
        history_start=history_start,
        warmup_sessions=warmup_sessions,
        security_list=security_list,
        daily_basic=daily_basic,
        calendar_days=calendar_days,
    )


def sign_input_from_store(
    store: LocalStoreSource,
    *,
    assets: Sequence[str] | None,
    start: dt.date,
    end: dt.date,
    warmup_sessions: int,
    minute: pl.DataFrame | None = None,
    calendar_days: Sequence[dt.date] | None = None,
) -> LocalMarketSignInput:
    """Build one interval's signing input from a shared local store read."""
    return compose_sign_input(
        store.daily,
        minute,
        assets,
        start,
        end,
        store.context.window,
        store.history_start,
        warmup_sessions,
        store.security_list,
        store.daily_basic,
        calendar_days,
    )


__all__ = [
    "LocalMarketIncomplete",
    "LocalMarketSignInput",
    "LocalStoreContext",
    "LocalStoreSource",
    "as_date",
    "optional_parquet",
    "read_bars",
    "read_local_store_context",
    "read_local_store_source",
    "compose_sign_input",
    "sign_input_from_store",
]
