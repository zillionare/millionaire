"""Read-only diagnostics for stored 30-minute sessions, independent of the live feed."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

import polars as pl

from quantide.core.market_time import market_now
from quantide.data import get_minute_bars_store
from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
from quantide.data.models.calendar import calendar
from quantide.data.stores.minute_bars import MinuteBarsStore
from quantide.service.data_coverage import expected_sessions
from quantide.service.local_minute_snapshot import MINUTE_SLOT_TIMES
from quantide.service.minute_backfill import (
    MINUTE_HISTORY_READY_TIME,
    _asset_lifespans,
    asset_interval,
)
from quantide.service.minute_gaps import suspension_evidence

_SLOT_BITS = {time: 1 << index for index, time in enumerate(MINUTE_SLOT_TIMES)}
_FULL = sum(_SLOT_BITS.values())
_SAMPLE_LIMIT = 20


@dataclass(frozen=True)
class MinuteIssue:
    asset: str
    day: dt.date
    mask: int
    rows: int
    suspended: bool

    @property
    def reason(self) -> str:
        if self.suspended:
            return "停牌记录与已存行情冲突"
        if not self.rows:
            return "全天缺失"
        missing = [t.strftime("%H:%M") for t, bit in _SLOT_BITS.items() if not self.mask & bit]
        issues = ["缺少有效行情：" + "、".join(missing)] if missing else []
        if self.rows > self.mask.bit_count():
            issues.append("存在重复、非标准时刻或无效价格")
        return "；".join(issues)


@dataclass(frozen=True)
class MinuteIntegrity:
    first: dt.date
    last: dt.date
    assets: int
    complete: int
    suspended: int
    absent: int
    abnormal: int
    examples: tuple[MinuteIssue, ...]


def _sessions(start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    if start > end or (end - start).days > 366:
        raise ValueError("请按时间顺序选择日期，每次最多校验一年。")
    now = market_now()
    cutoff = now.date() - dt.timedelta(days=int(now.time() < MINUTE_HISTORY_READY_TIME))
    end = min(end, cutoff)
    if start > end:
        raise ValueError("所选日期尚未到历史分钟线入库时间。")
    # A Friday calendar can cover a weekend end date, but never an unseen weekday.
    if end.weekday() >= 5:
        end -= dt.timedelta(days=end.weekday() - 4)
    if start > end:
        raise ValueError("所选区间没有可校验的交易日。")
    if start < calendar.epoch or end > calendar.end:
        raise ValueError("交易日历未覆盖校验区间，请先同步交易日历。")
    days = expected_sessions(start, end)
    if not days:
        raise ValueError("所选区间没有可校验的交易日。")
    return days


def _assets(scope: str, codes: str, master: dict[str, Any]) -> list[str]:
    if codes.strip():
        names = list(dict.fromkeys(re.split(r"[,，\s]+", codes.strip().upper())))
        if len(names) > 100 or any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", x) for x in names):
            raise ValueError("请填写至多 100 个带市场后缀的证券代码，例如 600000.SH。")
        return names
    if scope == "example_pool":
        return list(EXAMPLE_POOL_30M)
    if scope != "all_shsz":
        raise ValueError("请选择校验范围。")
    names = [asset for asset in master if asset.endswith((".SH", ".SZ"))]
    if not names:
        raise ValueError("沪深证券列表为空，请先同步证券列表。")
    return names


def _expected(assets: list[str], days: tuple[dt.date, ...], master: dict[str, Any]) -> pl.DataFrame:
    intervals = [(a, *asset_interval(master.get(a, {}), days[0], days[-1])) for a in assets]
    lifetimes = pl.DataFrame(intervals, schema=["asset", "first", "last"], orient="row")
    return (
        lifetimes.join(pl.DataFrame({"day": days}), how="cross")
        .filter(pl.col("day").is_between(pl.col("first"), pl.col("last")))
        .select("asset", "day")
    )


def _observed(store: MinuteBarsStore, assets: list[str], days: tuple[dt.date, ...]) -> pl.DataFrame:
    bars = store.get(assets=assets, start=days[0], end=days[-1], eager_mode=False)
    if not bars.collect_schema().names():
        return pl.DataFrame(
            schema={"asset": pl.String, "day": pl.Date, "mask": pl.UInt16, "rows": pl.UInt32}
        )
    # Each close has one bit. Duplicating one bar cannot replace a missing close.
    slot = pl.col("date").dt.time().replace_strict(_SLOT_BITS, default=0, return_dtype=pl.UInt16)
    valid = pl.all_horizontal(
        [pl.col(key).is_finite() & (pl.col(key) > 0) for key in ("open", "high", "low", "close")]
    )
    return (
        bars.lazy()
        .group_by("asset", pl.col("date").dt.date().alias("day"))
        .agg(
            pl.when(valid).then(slot).otherwise(0).bitwise_or().alias("mask"),
            pl.len().alias("rows"),
        )
        .collect()
    )


def _summarize(frame: pl.DataFrame, days: tuple[dt.date, ...]) -> MinuteIntegrity:
    if frame.is_empty():
        raise ValueError("所选标的在区间内没有上市交易日。")
    suspended = frame.filter(pl.col("suspended") & (pl.col("rows") == 0)).height
    active = frame.filter(~pl.col("suspended") | (pl.col("rows") > 0))
    errors = active.filter(
        pl.col("suspended") | (pl.col("mask") != _FULL) | (pl.col("rows") != len(_SLOT_BITS))
    )
    absent = errors.filter(pl.col("rows") == 0).height
    sample = errors.sort(["day", "asset"], descending=[True, False]).head(_SAMPLE_LIMIT)
    return MinuteIntegrity(
        first=days[0],
        last=days[-1],
        assets=frame["asset"].n_unique(),
        complete=active.height - errors.height,
        suspended=suspended,
        absent=absent,
        abnormal=errors.height - absent,
        examples=tuple(MinuteIssue(**row) for row in sample.iter_rows(named=True)),
    )


def check_minute_integrity(start: dt.date, end: dt.date, scope: str, codes: str) -> MinuteIntegrity:
    """Compare expected sessions with local bar close times, counting each asset-day once."""
    days = _sessions(start, end)
    master = _asset_lifespans()
    assets = _assets(scope, codes, master)
    store = get_minute_bars_store()
    expected = _expected(assets, days, master)
    actual = _observed(store, assets, days)
    evidence = suspension_evidence(store)
    inactive = [(a, dt.date.fromisoformat(day)) for a in assets for day in evidence.get(a, ())]
    halted = pl.DataFrame(inactive, schema={"asset": pl.String, "day": pl.Date}, orient="row")
    frame = (
        expected.join(actual, on=["asset", "day"], how="left")
        .join(halted.with_columns(suspended=pl.lit(True)), on=["asset", "day"], how="left")
        .with_columns(pl.col("rows", "mask").fill_null(0), pl.col("suspended").fill_null(False))
    )
    return _summarize(frame, days)
