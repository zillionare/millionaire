"""Signed local daily market for closed-month 1M strategy replay.

Monthly strategies consume raw daily OHLCV to build their own month bars and use
the local calendar to identify completed month ends and the next actual session.
This module keeps that path on the same frozen local daily snapshot as the
1d/30m gate, while requiring the strategy's declared warm-up and preserving
missing auxiliary values in warm-up history instead of manufacturing them.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from pathlib import Path

import polars as pl

from quantide.service.local_market_context import (
    LocalMarketSignInput,
    read_local_store_source,
    sign_input_from_store,
)
from quantide.service.local_market_snapshot import (
    DAILY_COLUMNS,
    LocalMarketFrames,
    LocalMarketIncomplete,
    _expected_window,
    _frames_from,
    _FramesInput,
    _require_complete,
    _signed_universe,
    _typed,
)


def read_local_store_monthly_market(
    data_home: str | Path,
    *,
    assets: Sequence[str] | None,
    start: dt.date,
    end: dt.date,
    warmup_sessions: int,
) -> LocalMarketFrames:
    """Read the local daily store plus enough real calendar for 1M execution."""
    store = read_local_store_source(data_home, start, end, warmup_sessions)
    _require_warmup_coverage(store.context.history, warmup_sessions)
    signed_calendar = _monthly_calendar_window(store.context.open_days, store.history_start, end)
    return _sign_monthly(
        sign_input_from_store(
            store,
            assets=assets,
            start=start,
            end=end,
            warmup_sessions=warmup_sessions,
            calendar_days=signed_calendar,
        )
    )


def _sign_monthly(source: LocalMarketSignInput) -> LocalMarketFrames:
    if source.calendar_days is None:
        raise LocalMarketIncomplete("1M 本地重检必须签名真实交易日历")
    window = tuple(sorted(set(source.sessions)))
    expected = _expected_window(window, source.window_start, source.end)
    history_start = source.history_start or source.window_start
    calendar_days = tuple(sorted(set(source.calendar_days)))
    if not set(expected).issubset(calendar_days):
        raise LocalMarketIncomplete("1M 签名日历未覆盖完整回测窗口")
    _require_warmup_coverage(
        tuple(day for day in calendar_days if day < source.window_start),
        source.warmup_sessions,
    )
    typed = _typed(source.daily).filter(
        (pl.col("date") >= history_start) & (pl.col("date") <= source.end)
    )
    universe = _signed_universe(source.assets, typed, expected)
    scoped = typed.filter(pl.col("asset").is_in(list(universe))).sort(["asset", "date"])
    _require_monthly_well_formed(scoped, expected)
    warmup = (
        tuple(day for day in calendar_days if day < source.window_start)[-source.warmup_sessions :]
        if source.warmup_sessions > 0
        else ()
    )
    _require_complete(scoped, universe, (*warmup, *expected))
    return _frames_from(
        _FramesInput(
            typed=typed,
            scoped=scoped,
            universe=universe,
            history_start=history_start,
            window_start=source.window_start,
            end=source.end,
            warmup_sessions=source.warmup_sessions,
            security_list=source.security_list,
            daily_basic=source.daily_basic,
            interval="1M",
            calendar_days=calendar_days,
        )
    )


def _require_warmup_coverage(history: Sequence[dt.date], required: int) -> None:
    if len(history) < required:
        raise LocalMarketIncomplete(
            f"1M 月线策略需要 {required} 个交易日预热，本地日历仅覆盖 {len(history)} 个"
        )


def _monthly_calendar_window(
    open_days: Sequence[dt.date], history_start: dt.date, end: dt.date
) -> tuple[dt.date, ...]:
    """Sign through the real end of ``end``'s month and its next open session."""
    current_month = tuple(
        day for day in open_days if (day.year, day.month) == (end.year, end.month)
    )
    if not current_month:
        raise LocalMarketIncomplete(f"交易日历缺少回测结束月 {end:%Y-%m}")
    month_last = current_month[-1]
    next_session = next((day for day in open_days if day > month_last), None)
    if next_session is None:
        raise LocalMarketIncomplete(
            f"交易日历在 {month_last.isoformat()} 后缺少下月首个交易日；1M 次月开盘执行时点无法验证"
        )
    return tuple(day for day in open_days if history_start <= day <= next_session)


def _require_monthly_well_formed(frame: pl.DataFrame, decision_days: tuple[dt.date, ...]) -> None:
    """Require raw feature history and complete real auxiliary data on run days."""
    if frame.is_empty():
        raise LocalMarketIncomplete("本地月线重检没有可用的日线历史")
    if frame.select(pl.struct(["asset", "date"]).is_duplicated().any()).item():
        raise LocalMarketIncomplete("本地日线存在重复的 (asset, date) 行")
    raw_columns = ("open", "high", "low", "close", "volume", "amount")
    raw_nulls = {name: frame[name].null_count() for name in raw_columns if frame[name].null_count()}
    if raw_nulls:
        detail = ", ".join(f"{name}={count}" for name, count in raw_nulls.items())
        raise LocalMarketIncomplete(f"1M 原始日线特征存在空值，不做填充：{detail}")
    _require_monthly_finite(frame)
    _require_monthly_prices(frame)
    window = frame.filter(pl.col("date").is_in(list(decision_days)))
    _require_monthly_execution_aux(window)


def _require_monthly_finite(frame: pl.DataFrame) -> None:
    numeric = tuple(name for name in DAILY_COLUMNS if name not in {"date", "asset", "is_st"})
    counts = {
        name: int(
            frame.select((pl.col(name).is_not_null() & ~pl.col(name).is_finite()).sum()).item()
        )
        for name in numeric
    }
    bad = {name: count for name, count in counts.items() if count}
    if bad:
        detail = ", ".join(f"{name}={count}" for name, count in bad.items())
        raise LocalMarketIncomplete(f"1M 日线含非有限值，不做填充：{detail}")


def _require_monthly_prices(frame: pl.DataFrame) -> None:
    bad = {
        name: int((frame[name] <= 0).sum())
        for name in ("open", "high", "low", "close")
        if int((frame[name] <= 0).sum())
    }
    if bad:
        detail = ", ".join(f"{name}<=0 共 {count} 行" for name, count in bad.items())
        raise LocalMarketIncomplete(f"1M 日线价格非正：{detail}")
    negative = {
        name: int((frame[name] < 0).sum())
        for name in ("volume", "amount")
        if int((frame[name] < 0).sum())
    }
    if negative:
        detail = ", ".join(f"{name}<0 共 {count} 行" for name, count in negative.items())
        raise LocalMarketIncomplete(f"1M 日线成交量/额为负：{detail}")


def _require_monthly_execution_aux(window: pl.DataFrame) -> None:
    fields = ("adjust", "is_st", "up_limit", "down_limit")
    missing = {name: window[name].null_count() for name in fields if window[name].null_count()}
    if missing:
        detail = ", ".join(f"{name}={count}" for name, count in missing.items())
        raise LocalMarketIncomplete(f"1M 撮合区间缺少日线辅助字段：{detail}")
    for name in ("adjust", "up_limit", "down_limit"):
        count = int((window[name] <= 0).sum())
        if count:
            raise LocalMarketIncomplete(
                f"1M 撮合区间缺少有效涨跌停/复权字段（{name}<=0 共 {count} 行）"
            )


__all__ = ["read_local_store_monthly_market"]
