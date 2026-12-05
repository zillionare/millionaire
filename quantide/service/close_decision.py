"""Decision and data timing for close-of-session execution.

Maintainer decision (2026-12-03, FR-6001): a 30-minute ``cheat_on_close`` run
must read its model inputs from the session's *last* 30-minute bucket, but the
two surfaces see that bucket at different moments:

* the **backtest** replays the bucket boundary and uses its final close as the
  model assumption (no historical forming snapshot is reconstructed);
* **paper/live** decide at ``session close − n`` minutes (default ``n = 3``) and
  read the bucket while it is still forming; the previous closed bucket
  (14:30) is never a proxy for it.

``next_open`` is unchanged on every surface: the signal is the closed bar and
the order waits for the next tradable bar's open.

This module is the single place that turns a callback instant into the
``(decision instant, data bar, data source)`` triple.  The strategy and the
runner must not re-derive it, otherwise the two ends can disagree silently.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Literal

from quantide.service.execution_clock import (
    cheat_on_close_decision_time,
    session_close_time,
)

#: Source of the last bucket's values that a decision reads.
CloseDataSource = Literal["final_close", "forming"]

#: The last intraday decision bucket spans this many minutes.
LAST_SLOT_MINUTES = 30


@dataclass(frozen=True)
class CloseDecision:
    """When a decision runs and which bucket values it may read.

    The planned instant and the actual callback are deliberately separate: a
    scheduler tick can land a little after ``close − n``, and the strategy must
    then read the quote visible *at that tick* and submit at that tick, not
    back-date the read or the order to the plan.
    """

    planned_time: datetime.datetime
    """Scheduled decision instant (``close − n``); kept for records only."""

    callback_time: datetime.datetime
    """Actual invocation instant; the latest instant whose data may be read."""

    data_bar: datetime.datetime
    """Bucket label whose values the model reads (15:00 for the last slot)."""

    source: CloseDataSource
    """``final_close`` in backtest, ``forming`` on paper/live."""

    is_last_slot: bool = False
    """Whether this decision reads the session's last 30m bucket."""

    decides_now: bool = True
    """Whether *this* callback is the one that may publish a decision.

    A backtest's ``cheat_on_close`` run is replayed at every closed bucket, but
    only the final bucket boundary has the final close the contract reads; an
    earlier callback would be a look-ahead and must not decide.  Paper/live
    decide inside ``[close − n, close)``.
    """

    missed_window: bool = False
    """The callback arrived after the close, so the window is gone.

    A missed window is explicit: no back-dated read, no previous closed bar as
    a proxy, and no post-close catch-up order.
    """


def _naive(value: datetime.datetime) -> datetime.datetime:
    """Return exchange-local naive time for naive or aware inputs."""
    if value.tzinfo is None:
        return value
    from quantide.config.settings import DEFAULT_TIMEZONE

    return value.astimezone(DEFAULT_TIMEZONE).replace(tzinfo=None)


def resolve_close_decision(
    moment: datetime.datetime,
    *,
    interval: str,
    execution_mode: str,
    lead_minutes: int,
    backtest: bool,
    calendar: Any = None,
) -> CloseDecision:
    """Resolve one 30m callback into its decision instant and data bar.

    For ``next_open`` (and any non-30m interval) the callback already happens on
    a closed bar, so the data bar is the callback instant itself.  For a 30m
    ``cheat_on_close`` run the callback is the session's last decision instant:
    the backtest reads the final close of the last bucket, paper/live read the
    forming bucket that will close at the session close.

    A lead that would fall outside the last bucket is rejected here as well as
    in :func:`quantide.service.backtest_options.resolve_execution`, so a caller
    that bypasses the resolver cannot silently read the wrong bucket.
    """
    naive = _naive(moment)
    if execution_mode != "cheat_on_close" or interval != "30m":
        return CloseDecision(
            planned_time=naive,
            callback_time=naive,
            data_bar=naive,
            source="final_close",
        )

    day = naive.date()
    close = session_close_time(calendar, day)
    close_at = datetime.datetime.combine(day, close)
    planned = cheat_on_close_decision_time(lead_minutes, calendar=calendar, day=day)
    planned_at = datetime.datetime.combine(day, planned)
    last_slot_start = close_at - datetime.timedelta(minutes=LAST_SLOT_MINUTES)
    if not last_slot_start < planned_at < close_at:
        raise ValueError(
            "30 分钟策略的 cheat_on_close 决策时点必须落在最后一个 30 分钟槛位内"
            f"（{last_slot_start:%H:%M}–{close_at:%H:%M}），当前 {planned_at:%H:%M}"
        )
    if backtest:
        # The engine replays the closed bucket boundary; the final close is
        # only known at the boundary, so every other callback is a look-ahead.
        decides_now = naive == close_at
        missed_window = naive > close_at
    else:
        decides_now = planned_at <= naive < close_at
        missed_window = naive >= close_at
    return CloseDecision(
        planned_time=planned_at,
        callback_time=naive,
        data_bar=close_at,
        source="final_close" if backtest else "forming",
        is_last_slot=True,
        decides_now=decides_now,
        missed_window=missed_window,
    )


def close_data_cutoff(decision: CloseDecision) -> datetime.datetime:
    """Instant the decision may read data up to.

    The backtest reads a final bar, so its cutoff is the bar boundary; paper
    reads the forming bucket as of the *actual* callback instant, never the
    future close and never a back-dated planned instant.
    """
    if decision.source == "forming":
        return decision.callback_time
    return decision.data_bar


def order_time(decision: CloseDecision) -> datetime.datetime:
    """Return the execution timestamp passed to the broker for this decision.

    A final-close fill is matched at the bar boundary (15:00); a forming
    decision is submitted at the actual callback instant (14:57, or 14:58 when
    the scheduler tick was late) and filled from the then-current quote.  Those
    are deliberately different inputs.
    """
    return close_data_cutoff(decision)


__all__ = [
    "CloseDataSource",
    "CloseDecision",
    "LAST_SLOT_MINUTES",
    "close_data_cutoff",
    "order_time",
    "resolve_close_decision",
]
