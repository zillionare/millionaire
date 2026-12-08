"""Shared compatibility boundary for historical bars and broker bar-view facades."""

import datetime
from typing import TYPE_CHECKING, Any, Protocol, cast

import polars as pl

from quantide.config.settings import get_timezone
from quantide.core.bar_schema import bar_schema
from quantide.core.enums import FrameType


class _TradingCalendar(Protocol):
    def day_shift(self, start: datetime.date, offset: int) -> datetime.date: ...


class _BarView(Protocol):
    def get_history(
        self,
        asset: str,
        count: int,
        end_dt: datetime.datetime | None = None,
        frame_type: FrameType | str = FrameType.DAY,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame: ...

    def get_bars_range(
        self,
        assets: list[str] | None,
        start_dt: datetime.date | datetime.datetime,
        end_dt: datetime.date | datetime.datetime | None = None,
        adjust: str | None = None,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame: ...


def previous_session(calendar: _TradingCalendar, today: datetime.date) -> datetime.date:
    """Use the exchange calendar, retaining the documented fallback for tiny test calendars."""
    try:
        return calendar.day_shift(today, -1)
    except Exception:
        return today - datetime.timedelta(days=1)


def history_end(
    end_dt: datetime.date | datetime.datetime | None,
    today: datetime.date | None,
    calendar: _TradingCalendar,
) -> datetime.date | None:
    """Keep completed-bar queries before the session open on the previous session."""
    end = end_dt.date() if isinstance(end_dt, datetime.datetime) else end_dt or today
    if isinstance(end_dt, datetime.datetime) and end_dt.time() <= datetime.time(9, 30):
        return previous_session(calendar, end_dt.date())
    return end


def causal_history_bound(
    end_dt: datetime.date | datetime.datetime | None,
    clock: datetime.datetime | None,
    calendar: _TradingCalendar,
    frame_type: FrameType | str,
) -> datetime.datetime | None:
    """Return the latest instant whose bar may be visible to a decision.

    The virtual clock is the hard ceiling: a caller can narrow the window with
    ``end_dt`` but can never read past the instant the strategy is executing
    at.  A ``datetime`` ``end_dt`` is a wall-clock instant; a ``date`` ``end_dt``
    means "through the end of that session" and is still capped by the clock, so
    it never expands the caller's explicitly requested window.  When both are
    absent the caller keeps the existing default-window semantics (``None``).
    For daily bars a bar becomes visible only after its session close, so an
    intraday decision may see at most the previous session's completed bar.
    Minute bars are visible once their bucket has closed, so the boundary is the
    most recent closed bucket at or before the effective instant.
    """
    end_instant = _end_instant(end_dt)
    clock_instant = _naive(clock) if isinstance(clock, datetime.datetime) else None
    effective: datetime.datetime | None
    if clock_instant is not None:
        effective = clock_instant if end_instant is None else min(end_instant, clock_instant)
    else:
        effective = end_instant
    if effective is None:
        return None
    resolved = frame_type if isinstance(frame_type, FrameType) else _coerce_frame_type(frame_type)
    if resolved is FrameType.DAY:
        return _completed_daily_bound(effective, calendar)
    if resolved in _MINUTE_FRAME_TYPES:
        return _completed_minute_bound(effective, calendar, resolved)
    return effective


def _end_instant(end_dt: datetime.date | datetime.datetime | None) -> datetime.datetime | None:
    """Normalize a caller cutoff to a comparable exchange-local instant.

    Both sides of the clock comparison are reduced to naive exchange-local wall
    time, matching :meth:`BacktestBroker._exchange_clock` and the matcher's
    ``label.replace(tzinfo=None)`` convention, so an aware clock and a naive or
    aware ``end_dt`` compare without a tz-aware/naive ``TypeError``.
    """
    if isinstance(end_dt, datetime.datetime):
        return _naive(end_dt)
    if isinstance(end_dt, datetime.date):
        return datetime.datetime.combine(end_dt, datetime.time(23, 59, 59))
    return None


def _naive(moment: datetime.datetime) -> datetime.datetime:
    """Convert an aware instant to exchange-local wall time, then drop tzinfo.

    A plain ``replace(tzinfo=None)`` would read the same absolute instant
    differently depending on the source zone (Shanghai 16:00 and the equivalent
    UTC 08:00 would land on different days).  Aware values are first converted
    to the exchange timezone, so equal instants collapse to the same wall time.
    """
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(get_timezone()).replace(tzinfo=None)


_MINUTE_FRAME_TYPES = frozenset(
    {FrameType.MIN1, FrameType.MIN5, FrameType.MIN15, FrameType.MIN30, FrameType.MIN60}
)
_MINUTE_FRAME_DELTAS = {
    FrameType.MIN1: datetime.timedelta(minutes=1),
    FrameType.MIN5: datetime.timedelta(minutes=5),
    FrameType.MIN15: datetime.timedelta(minutes=15),
    FrameType.MIN30: datetime.timedelta(minutes=30),
    FrameType.MIN60: datetime.timedelta(minutes=60),
}


def _coerce_frame_type(frame_type: FrameType | str) -> FrameType:
    """Normalize the string aliases strategies use into a FrameType."""
    text = str(frame_type or "").strip()
    if not text:
        return FrameType.DAY
    aliases = {
        "1d": FrameType.DAY,
        "day": FrameType.DAY,
        "d": FrameType.DAY,
        "30m": FrameType.MIN30,
        "m30": FrameType.MIN30,
        "60m": FrameType.MIN60,
        "m60": FrameType.MIN60,
        "15m": FrameType.MIN15,
        "m15": FrameType.MIN15,
        "5m": FrameType.MIN5,
        "m5": FrameType.MIN5,
        "1m": FrameType.MIN1,
        "m1": FrameType.MIN1,
        "1w": FrameType.WEEK,
        "1M": FrameType.MONTH,
    }
    if text in aliases:
        return aliases[text]
    return FrameType(text)


def _completed_daily_bound(
    moment: datetime.datetime, calendar: _TradingCalendar
) -> datetime.datetime:
    """Round a moment up to the first session whose daily bar is complete.

    A daily bar becomes visible only after the session close on its trade day.
    """
    day = moment.date()
    if moment.time() < _session_close(calendar, day):
        day = previous_session(calendar, day)
    return datetime.datetime.combine(day, _session_close(calendar, day))


def _completed_minute_bound(
    moment: datetime.datetime,
    calendar: _TradingCalendar,
    frame_type: FrameType,
) -> datetime.datetime:
    """Return the latest bucket whose close is at or before ``moment``."""
    floor = getattr(calendar, "floor", None)
    if callable(floor):
        try:
            return cast(datetime.datetime, floor(moment, frame_type))
        except Exception:
            pass
    step = _MINUTE_FRAME_DELTAS[frame_type]
    return moment.replace(second=0, microsecond=0) - step


def _session_close(calendar: _TradingCalendar, day: datetime.date) -> datetime.time:
    """Read the exchange close for ``day`` when the calendar exposes one."""
    lookup = getattr(calendar, "session_close_time", None)
    if callable(lookup):
        try:
            value = lookup(day)
            if isinstance(value, datetime.time):
                return value
        except Exception:
            pass
    return datetime.time(15, 0)


def empty_history() -> pl.DataFrame:
    """Return a fresh, typed empty historical daily-bar frame."""
    return pl.DataFrame(schema=bar_schema())


def history_source(primary: Any, fallback: Any, fallback_ready: bool = True) -> Any:
    """Select an available history interface without issuing a request."""
    if primary is not None and (hasattr(primary, "get_history") or hasattr(primary, "get_bars")):
        return primary
    return fallback if fallback_ready else None


def provider_history(
    provider: Any,
    asset: str,
    count: int,
    end_date: datetime.date | None,
    frame_type: str,
    *,
    eager: bool | None = None,
) -> Any:
    """Retain each caller's eager/adjustment semantics at a single provider dispatch."""
    if provider is None:
        return None
    if hasattr(provider, "get_history"):
        return provider.get_history(asset, count, end_date, frame_type)
    if not hasattr(provider, "get_bars"):
        return None
    options = {"n": count, "end": end_date, "assets": [asset], "adjust": None}
    if eager is not None:
        options["eager_mode"] = eager
    return provider.get_bars(**options)


class BarViewFacade:
    """Expose range reads through the broker's configured historical/live view."""

    if TYPE_CHECKING:
        _bar_view: _BarView

    def get_bars_range(
        self,
        assets: list[str] | None,
        start_dt: datetime.date | datetime.datetime,
        end_dt: datetime.date | datetime.datetime | None = None,
        adjust: str | None = None,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame:
        """Delegate a range read to the broker-owned bar view."""
        return self._bar_view.get_bars_range(
            assets, start_dt, end_dt, adjust=adjust, include_forming_bar=include_forming_bar
        )
