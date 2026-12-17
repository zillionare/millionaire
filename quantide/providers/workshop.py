"""Shared snapshot contract for workshop sampling and opted-in realtime publishers."""

from __future__ import annotations

import datetime as dt
import math
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from loguru import logger

from quantide.config.settings import DEFAULT_TIMEZONE
from quantide.core.market_time import market_now
from quantide.core.market_values import datetime_or_none
from quantide.core.scheduler import scheduler
from quantide.service.scheduled_jobs import remove_owned_jobs

SYMBOL = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
NUMBERS = (
    "open",
    "high",
    "low",
    "price",
    "prev_close",
    "volume",
    "amount",
    "up_limit",
    "down_limit",
)
JOB = "workshop_quote_snapshots"
OPEN_RETRIES = (15, 40)
Row = dict[str, Any]


class QuoteError(ValueError):
    """A contract error, containing field names but no vendor response or secrets."""


def opening_minute(now: dt.datetime) -> bool:
    return now.hour == 9 and now.minute == 25


def request_slot(now: dt.datetime) -> str:
    """Permit at most one public request per slot, even if a callback runs twice."""
    slot = sum(now.second >= second for second in OPEN_RETRIES) if opening_minute(now) else 0
    return f"{now.isoformat(timespec='minutes')}:{slot}"


def pending_open(row: Row) -> bool:
    """Recognize a live zero placeholder without substituting the last price."""
    return type(row.get("open")) in (int, float) and row["open"] == 0


def polling_time(now: dt.datetime) -> bool:
    """Leave one polling interval after each close for the final exchange print."""
    tm = now.time()
    return dt.time(9, 25) <= tm < dt.time(11, 32) or dt.time(13) <= tm < dt.time(15, 2)


def _stamp(value: Any, now: dt.datetime | None) -> dt.datetime:
    stamp = datetime_or_none(value)
    if stamp is None:
        raise QuoteError("ts 需要交易所日期和时刻，使用 ISO 格式。")
    if stamp.tzinfo:
        stamp = stamp.astimezone(DEFAULT_TIMEZONE).replace(tzinfo=None)
    tm = stamp.time()
    if not (dt.time(9, 25) <= tm <= dt.time(11, 30) or dt.time(13) <= tm <= dt.time(15)):
        raise QuoteError("ts 不在开盘集合竞价结束至收盘的交易时段内。")
    if now and (stamp.date() != now.date() or not 0 <= (now - stamp).total_seconds() <= 150):
        raise QuoteError("ts 跨日、超前或延迟超过 150 秒。")
    return stamp


def _positive(value: Any, key: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise QuoteError(f"{key} 必须是有限正数；无成交请跳过，不填零。")
    return float(value)


def snapshot(row: Any, now: dt.datetime | None = None) -> Row:
    """Return only canonical fields. Without a clock this checks a fixture, not freshness."""
    if not isinstance(row, dict) or not SYMBOL.fullmatch(str(row.get("asset"))):
        raise QuoteError("asset 必须是带市场后缀的六位代码，如 600000.SH。")
    values = {k: _positive(row.get(k), k) for k in NUMBERS}
    low, high = values["low"], values["high"]
    if not all(low <= values[k] <= high for k in ("open", "price")):
        raise QuoteError("open、price 必须在当日 low 和 high 之间。")
    if not values["down_limit"] <= low <= high <= values["up_limit"]:
        raise QuoteError("当日最高、最低价超出涨跌停价格带。")
    average = values["amount"] * 10 / values["volume"]
    if not low - 0.02 <= average <= high + 0.02:
        raise QuoteError("成交均价超出当日价格范围；volume 用累计手，amount 用累计千元。")
    return {"asset": row["asset"], "ts": _stamp(row.get("ts"), now).isoformat(), **values}


def read_batch(
    fetch: Callable[..., Any],
    normalize: Callable[..., Any],
    symbols: list[str],
    *,
    live: bool = False,
) -> list[Row]:
    """Convert a single subscription snapshot, rejecting duplicates and unsolicited assets."""
    requested = set(symbols)
    seen: set[str] = set()
    rows = []
    for raw in fetch(symbols.copy()):
        row = normalize(raw)
        asset = row.get("asset") if isinstance(row, dict) else None
        if not isinstance(asset, str) or asset not in requested or asset in seen:
            raise QuoteError("存在未订阅或重复返回的证券。")
        seen.add(asset)
        # A zero opening price is a placeholder, never a confirmed trade. Retain
        # the requested universe so missing opening evidence cannot pass the day.
        if live and pending_open(row):
            continue
        rows.append(snapshot(row))
    return rows


def await_quote_time(rows: list[Row], clock: Callable[[], dt.datetime]) -> dt.datetime:
    """Wait out small clock offsets once per batch. Never publish a future timestamp."""
    now = clock()
    offsets = [(dt.datetime.fromisoformat(r["ts"]) - now).total_seconds() for r in rows]
    delay = max((seconds for seconds in offsets if 0 < seconds <= 3), default=0.0)
    if delay:
        time.sleep(delay)
        return clock()
    return now


def advances(previous: Row, row: Row) -> bool:
    """Ignore exact duplicates, reject rewinds and changing session facts."""
    if previous == row:
        return False
    if not previous or previous["ts"][:10] != row["ts"][:10]:
        return True
    if previous["ts"] >= row["ts"]:
        raise QuoteError("ts 倒序或同一时间的快照冲突。")
    for key in ("open", "prev_close", "up_limit", "down_limit"):
        if previous[key] != row[key]:
            raise QuoteError(f"{key} 盘中改变。")
    if (
        any(previous[k] > row[k] for k in ("volume", "amount", "high"))
        or previous["low"] < row["low"]
    ):
        raise QuoteError("累计量额回退或日内高低价范围缩小。")
    return True


class WorkshopPublisher:
    """Provide the same subscription and lifecycle contract for every polling adapter."""

    def __init__(
        self,
        fetch: Callable[..., Any],
        normalize: Callable[..., Any],
        publish: Callable[..., Any],
        subscribed_symbols: Callable[[], Iterable[str]],
        *,
        retry_open: bool = False,
    ) -> None:
        self.fetch = fetch
        self.normalize = normalize
        self.publish = publish
        self.subscribed = subscribed_symbols
        self._lock = threading.RLock()
        self._scheduled = False
        self._last: dict[str, Row] = {}
        self._retry_open = retry_open
        self._pending: set[str] = set()
        self._opening_day: dt.date | None = None

    def start(self) -> None:
        with self._lock:
            if not self._scheduled:
                scheduler.add_job(
                    self.poll,
                    "cron",
                    second=",".join(map(str, (0, *OPEN_RETRIES))) if self._retry_open else 0,
                    id=JOB,
                    replace_existing=True,
                    coalesce=True,
                    max_instances=1,
                )
                self._scheduled = True

    def stop(self) -> None:
        if self._scheduled:
            remove_owned_jobs(self, scheduler, (JOB,))

    def _targets(self, now: dt.datetime) -> list[str]:
        if self._retry_open and now.second >= OPEN_RETRIES[0] and not opening_minute(now):
            return []
        symbols = {s for s in self.subscribed() if SYMBOL.fullmatch(s)}
        if opening_minute(now):
            if self._opening_day == now.date() and self._retry_open:
                symbols.intersection_update(self._pending)
            self._opening_day = now.date()
            self._pending = symbols.copy()
        return sorted(symbols)

    def poll(self) -> None:
        from quantide.data.models.calendar import calendar

        now = market_now()
        if not self._scheduled or not polling_time(now) or not calendar.is_trade_day(now):
            return
        symbols = self._targets(now)
        if not symbols:
            return
        try:
            rows = read_batch(self.fetch, self.normalize, symbols, live=True)
            await_quote_time(rows, market_now)
            with self._lock:
                if self._scheduled:
                    self._emit(rows, market_now())
        except Exception:
            logger.warning("实时行情扩展读取失败，请检查权限、字段和订阅范围。")

    def _emit(self, rows: list[Row], now: dt.datetime) -> None:
        quotes, limits = {}, {}
        subscribed = set(self.subscribed())
        for row in rows:
            asset = row["asset"]
            try:
                snapshot(row, now)
                if asset not in subscribed or not advances(self._last.get(asset, {}), row):
                    continue
            except QuoteError as exc:
                logger.warning("{} 实时行情已拒绝：{}", asset, exc)
                continue
            quotes[asset] = {**row, "ts": dt.datetime.fromisoformat(row["ts"])}
            limits[asset] = {key: row[key] for key in ("up_limit", "down_limit")}
        if quotes:
            self.publish(quotes, limits)
            self._pending.difference_update(quotes)
            self._last.update({r["asset"]: r for r in rows if r["asset"] in quotes})
