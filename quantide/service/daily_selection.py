"""Recover a paper next-open decision while its opening auction is still ahead."""

from __future__ import annotations

import copy
import datetime as dt
from typing import TYPE_CHECKING

from loguru import logger

from quantide.data.models.calendar import calendar
from quantide.service.execution_clock import session_close_time
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.shadow_support import position_snapshots
from quantide.service.strategy_signals import ACTUAL, TERMINAL_STATUSES, store_for

if TYPE_CHECKING:
    from quantide.service.strategy_session import StrategySession


AUCTION_START = dt.time(9, 15)


def overnight_day(now: dt.datetime) -> dt.date | None:
    """Only the immediately preceding close may still have an actionable signal."""
    try:
        today = now.date()
        trading = calendar.is_trade_day(today)
        if trading and now.time() >= AUCTION_START:
            return None
        previous = calendar.day_shift(today, -1 if trading else 0)
        target = calendar.day_shift(previous, 1)
        # A truncated calendar clamps day_shift. Never infer a target from weekdays.
        if previous >= today or target < today or (trading and target != today):
            return None
        if not trading and target == today:
            return None
        return previous
    except (ValueError, RuntimeError, IndexError, TypeError):
        return None


def close_moment(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, session_close_time(calendar, day))


def _paper_view(session: StrategySession, day: dt.date) -> ShadowBroker | None:
    """Read the paper account on its closing basis without moving the service clock."""
    runtime = session.runtime
    port = getattr(runtime.broker, "port", runtime.broker)
    positions = getattr(port, "positions", {})
    values = positions.values() if isinstance(positions, dict) else positions
    if any(getattr(pos, "dt", day) != day for pos in values):
        # T+1 settlement may already have adjusted share counts. Only an exact
        # T0 snapshot can supply their former basis.
        prior = session.manager.tracking_store.latest_daily(runtime.runtime_id, "actual")
        if not prior or prior["date"] != day.isoformat():
            return None
        cash, holdings = prior["cash"], prior["positions"]
    else:
        cash, holdings = float(port.cash), position_snapshots(port)
    return ShadowBroker(
        portfolio_id=runtime.portfolio_id,
        principal=runtime.principal,
        cash=cash,
        positions=holdings,
        trade_date=day,
        config=runtime.config,
        strategy_cls=type(session.strategy),
        execution_plan=runtime.execution_plan,
    )


def _already_decided(session: StrategySession, day: dt.date) -> bool:
    store = store_for(session.manager.tracking_store.path)
    signal = store.get(session.runtime.runtime_id, source=ACTUAL, slot=day.isoformat())
    return signal is not None and signal.status in TERMINAL_STATUSES


async def recover_paper_selection(session: StrategySession, now: dt.datetime) -> None:
    """Run on the owning strategy thread, never concurrently with its normal tick."""
    if session.interval != "1d" or not session.queued or session.runtime.mode != "paper":
        return
    if session.retry_selection_at and now < session.retry_selection_at:
        return
    try:
        await _recover(session, now)
    except Exception:
        session.retry_selection_at = now + dt.timedelta(minutes=1)
        logger.exception("盘前选股补算失败，稍后重试 {}", session.runtime.runtime_id)


async def _recover(session: StrategySession, now: dt.datetime) -> None:
    day = overnight_day(now)
    if day is None or (session.last_decision and session.last_decision >= day):
        return
    moment = close_moment(day)
    if session.manager._next_open_decision_day(moment) != day:
        return
    if _already_decided(session, day):
        session.last_decision = day
        return
    session.retry_selection_at = now + dt.timedelta(minutes=1)
    view = _paper_view(session, day)
    if view is None:
        logger.warning("缺少 {} 收盘持仓，暂缓补算 {}", day, session.runtime.runtime_id)
        return
    # The strategy reads historical prices and its own holdings. Only the normal
    # next-open proxy may write intents, always under the actual runtime id.
    original = session.strategy
    # Model loading, feature caches and the historical broker belong to this call only.
    session.strategy = copy.copy(original)
    try:
        session.strategy.broker = view
        prepare = getattr(session.strategy, "prepare_replay_model", None)
        if callable(prepare) and not prepare(day):
            logger.warning("缺少 {} 可用模型，暂缓补算 {}", day, session.runtime.runtime_id)
            return
        await session._daily_signal(moment, view=view)
        if session.last_decision == day:
            logger.info("仿真盘前选股补算完成 {} 信号日 {}", session.runtime.runtime_id, day)
    finally:
        session.strategy = original


def daily_ready_moment(now: dt.datetime, start: dt.date, end: dt.date) -> dt.datetime | None:
    """Resolve the decision close covered by this sync, including overnight recovery."""
    if now.time() < dt.time(15) or end < now.date():
        previous = overnight_day(now)
        if previous is None:
            return None
        now = close_moment(previous)
    return now if start <= now.date() <= end else None
