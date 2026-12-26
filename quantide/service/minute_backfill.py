"""BaoStock minute backfill, capability checks and evidence-based memory eviction."""

from __future__ import annotations

import datetime
import threading
from collections.abc import Callable, Iterable
from typing import Any, Protocol

import pandas as pd
from loguru import logger

from quantide.core.enums import FrameType
from quantide.core.market_time import market_now
from quantide.data.fetchers.baostock_session import baostock_batch
from quantide.data.fetchers.capabilities import SOURCE_CAPABILITIES, require_source_asset

MINUTE_HISTORY_START = datetime.date(2020, 1, 2)
MINUTE_HISTORY_READY_TIME = datetime.time(17, 30)


class _BackfillParams(Protocol):
    start_date: datetime.date
    end_date: datetime.date
    minute_frequency: str
    minute_assets: list[str]


def _minute_history_end(
    end_date: datetime.date, now: datetime.datetime | None = None
) -> datetime.date | None:
    """Return the last closed session eligible for historical download."""
    from quantide.data.models.calendar import calendar

    now = now or market_now()
    today = now.date()
    if end_date < today:
        return end_date
    trading = calendar.is_trade_day(today)
    if trading and now.time() >= MINUTE_HISTORY_READY_TIME:
        return today
    try:
        return calendar.day_shift(today, -1 if trading else 0)
    except Exception:
        return None


def _minute_source_scope(
    source: str | None, exchanges: Iterable[str] | None
) -> tuple[str, Any, set[str], set[str]]:
    active_source = source
    if not active_source:
        from quantide.data.fetchers.registry import get_data_fetcher

        fetcher = get_data_fetcher()
        active_source = (
            fetcher.minute_source_name() if hasattr(fetcher, "minute_source_name") else "baostock"
        )
    capability = SOURCE_CAPABILITIES.get(active_source, SOURCE_CAPABILITIES["baostock"])
    requested = {str(ex).strip().upper() for ex in (exchanges or ()) if str(ex).strip()}
    allowed = set(capability.exchanges) & requested if requested else set(capability.exchanges)
    return active_source, capability, requested, allowed


def _explicit_minute_assets(explicit: Iterable[str], requested: set[str]) -> list[str]:
    assets = list(dict.fromkeys(str(asset).strip().upper() for asset in explicit))
    if requested:
        assets = [asset for asset in assets if asset.rsplit(".", 1)[-1].upper() in requested]
    return assets


def resolve_minute_assets(
    explicit: Iterable[str] | None,
    *,
    source: str | None = None,
    exchanges: Iterable[str] | None = None,
) -> list[str]:
    """Resolve supported minute assets from user scope intersected with source capability."""
    active_source, capability, requested, allowed_exchanges = _minute_source_scope(
        source, exchanges
    )
    explicit_assets = _explicit_minute_assets(explicit, requested) if explicit else None
    if explicit_assets:
        assets = explicit_assets
        for asset in assets:
            require_source_asset(active_source, asset)
    else:
        from quantide.data.models.stocks import stock_list

        if stock_list.size == 0:
            raise RuntimeError("分钟同步需要证券列表，当前为空")
        assets = [
            str(asset)
            for asset in stock_list.data["asset"].to_list()
            if capability.supports(str(asset))
            and str(asset).rsplit(".", 1)[-1].upper() in allowed_exchanges
        ]
    from quantide.data.datasets.ownership import exclude_provider_owned_assets

    assets = exclude_provider_owned_assets(assets, "bars:30m")
    if not explicit:
        logger.info(
            "分钟源 {} 覆盖市场 {}（本次过滤 {}），此次 {} 个标的",
            active_source,
            capability.exchanges,
            sorted(allowed_exchanges),
            len(assets),
        )
    return assets


def _asset_lifespans() -> dict[str, dict[str, Any]]:
    from quantide.data.models.stocks import stock_list

    return {str(row["asset"]): row for row in stock_list.data.to_dicts()}


def _date_value(value: Any) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    return value if isinstance(value, datetime.date) else None


def asset_interval(
    metadata: dict[str, Any], start: datetime.date, end: datetime.date
) -> tuple[datetime.date, datetime.date]:
    """Clip a source request to the security's documented listing lifetime."""
    return (
        max(start, _date_value(metadata.get("list_date")) or start),
        min(end, _date_value(metadata.get("delist_date")) or end),
    )


def pending_ranges(
    assets: Iterable[str],
    last_dates: dict[str, datetime.date],
    start: datetime.date,
    end: datetime.date,
    coverage: dict[str, datetime.date | None] | None = None,
) -> list[tuple[str, datetime.date, datetime.date]]:
    """Build incremental ranges per security, retaining older in-memory coverage."""
    from quantide.data.models.calendar import calendar

    pending = []
    lifespans = _asset_lifespans()
    for asset in assets:
        first, last_day = asset_interval(lifespans.get(asset, {}), start, end)
        if coverage is not None:
            gap = coverage.get(asset)
            if gap is None:
                continue
            first = max(first, gap)
        else:
            last = last_dates.get(asset)
            if last is not None and last >= first:
                first = calendar.shift(last, 1, FrameType.DAY)
        if first <= last_day:
            pending.append((asset, first, last_day))
    return pending


def _inactive_session_evidence(
    adapter: Any,
    asset: str,
    frame: pd.DataFrame,
    start: datetime.date,
    end: datetime.date,
    period: str,
) -> set[datetime.date]:
    """Resolve missing sessions only from explicit source suspension status.

    Only a missing session explicitly reported suspended counts.  A status row
    for a day that actually has bars, for a day outside the requested range, or
    for a different security (already filtered by the fetcher) is contradictory
    evidence and is ignored, so an anomalous response can never persist a day as
    "no need to refetch".
    """
    from quantide.data.models.calendar import calendar
    from quantide.service.minute_coverage import missing_minute_sessions

    missing = set(missing_minute_sessions(frame, start, end, period, calendar))
    if not missing:
        return set()
    fetch_status = getattr(adapter, "fetch_trading_status", None)
    if fetch_status is None:
        return set()
    status = fetch_status(asset, start, end)
    if status is None or status.empty:
        return set()
    suspended: set[datetime.date] = set()
    for row in status.to_dict("records"):
        day = row.get("date")
        if isinstance(day, datetime.datetime):
            day = day.date()
        if not isinstance(day, datetime.date):
            continue
        if str(row.get("tradestatus")) == "0" and day in missing:
            suspended.add(day)
    return suspended


def _raise_if_auth_error(errors: Iterable[Any]) -> None:
    from quantide.data.fetchers.budget import (
        DataSourceErrorKind,
        SourceSyncError,
        source_error_kind,
    )

    for item in errors:
        msg = item[2] if len(item) > 2 else item[-1]
        if source_error_kind(msg) is DataSourceErrorKind.AUTH_ERROR:
            raise SourceSyncError(
                f"分钟同步中止（账户鉴权失败）：{msg}",
                kind=DataSourceErrorKind.AUTH_ERROR,
            )


def _daily_cutoff(params: _BackfillParams, now: datetime.datetime) -> datetime.datetime | None:
    """Yield between assets when an old maintenance plan crosses daily publication."""
    if getattr(params, "origin", "") != "minute30_maintenance":
        return None
    from quantide.data.models.calendar import calendar

    if now.time() >= MINUTE_HISTORY_READY_TIME or not calendar.is_trade_day(now.date()):
        return None
    return datetime.datetime.combine(now.date(), MINUTE_HISTORY_READY_TIME, tzinfo=now.tzinfo)


class MinuteBackfill:
    """Commit and evict one verified asset interval at a time."""

    def __init__(
        self,
        params: _BackfillParams,
        cancel: threading.Event,
        publish: Callable[[dict[str, Any]], None],
    ) -> None:
        from quantide.data import get_minute_bars_store

        self.params = params
        self.cancel = cancel
        self._yield_at = _daily_cutoff(params, market_now())
        self.publish = publish
        self.store = get_minute_bars_store()
        self.end = _minute_history_end(params.end_date)
        self.period = str(params.minute_frequency or "30")
        if self.period not in {"5", "15", "30", "60"}:
            raise ValueError("BaoStock 分钟周期仅支持 5/15/30/60")

    def run(self) -> None:
        """Close the source on all exits and fail the task for any incomplete asset."""
        from quantide.data.fetchers.registry import get_data_fetcher

        fetcher = get_data_fetcher()
        minute_source = (
            fetcher.minute_source_name() if hasattr(fetcher, "minute_source_name") else "baostock"
        )
        assets = resolve_minute_assets(
            self.params.minute_assets,
            source=minute_source,
            exchanges=getattr(self.params, "minute_exchanges", None),
        )
        if self.end is None:
            raise RuntimeError("无法确定已收盘的分钟回补日期，请检查交易日历")
        from quantide.service.minute_gaps import coverage_starts

        start = max(self.params.start_date, MINUTE_HISTORY_START)
        pending = pending_ranges(
            assets,
            {},
            start,
            self.end,
            coverage=coverage_starts(self.store, assets, start, self.end, self.period),
        )
        if not pending:
            return
        failures = 0
        try:
            with baostock_batch():
                for index, (asset, start, end) in enumerate(pending, start=1):
                    if self._yield_at and market_now() >= self._yield_at:
                        logger.info("分钟历史补齐让出同步任务给盘后数据维护，已写入的数据保留")
                        self.cancel.set()
                    if self.cancel.is_set():
                        return
                    if not self._commit_asset(fetcher, asset, start, end):
                        failures += 1
                    self._progress(index, len(pending))
        finally:
            if hasattr(fetcher, "close"):
                fetcher.close()
        if failures:
            raise RuntimeError(f"分钟回补有 {failures} 只标的失败，未覆盖的内存数据予以保留")

    def _persist_asset_result(
        self,
        asset: str,
        start: datetime.date,
        end: datetime.date,
        frame: pd.DataFrame,
        inactive: set[datetime.date],
    ) -> None:
        from quantide.data.datasets.ownership import market_of, provider_owned_markets
        from quantide.service.data_sync import _to_minute_bars_frame
        from quantide.service.minute_bar_aggregator import minute_bar_aggregator
        from quantide.service.minute_gaps import record_suspensions

        if market_of(asset) in provider_owned_markets("bars:30m"):
            return
        if not frame.empty and set(frame["asset"]) != {asset}:
            raise RuntimeError(f"分钟源返回了不匹配的标的: {asset}")
        if not frame.empty:
            self.store.append_data(_to_minute_bars_frame(frame))
        record_suspensions(self.store, asset, start, end, inactive)
        minute_bar_aggregator.clear_between(start, end, assets=[asset])

    def _commit_asset(
        self, adapter: Any, asset: str, start: datetime.date, end: datetime.date
    ) -> bool:
        from quantide.data.fetchers.baostock_minute import BaostockThrottledError
        from quantide.data.fetchers.budget import SourceSyncError
        from quantide.data.models.calendar import calendar
        from quantide.service.minute_coverage import require_minute_coverage

        try:
            frame, errors = adapter.fetch_minute_bars(
                asset, start, end, period=self.period, count=100000
            )
            if errors:
                _raise_if_auth_error(errors)
                raise RuntimeError(str(errors))
            inactive = _inactive_session_evidence(adapter, asset, frame, start, end, self.period)
            require_minute_coverage(frame, start, end, self.period, calendar, inactive)
            self._persist_asset_result(asset, start, end, frame, inactive)
        except (BaostockThrottledError, SourceSyncError):
            raise
        except Exception as exc:
            logger.warning("分钟回补失败 {}: {}", asset, exc)
            return False
        return True

    def _progress(self, index: int, total: int) -> None:
        if index == 1 or index % 10 == 0 or index == total:
            self.publish(
                {
                    "task_id": "",
                    "stage": "minute_bars",
                    "progress": min(int(index * 100 / total), 99),
                    "message": f"分钟回补 {index}/{total}",
                }
            )
