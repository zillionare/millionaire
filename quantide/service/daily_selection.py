"""Recover a paper next-open decision while its opening auction is still ahead."""

from __future__ import annotations

import copy
import datetime as dt
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.data.models.calendar import calendar
from quantide.service.execution_clock import session_close_time
from quantide.service.session_factors import roll_paper_positions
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


def _resolve_paper_state(
    session: StrategySession, port: Any, day: dt.date
) -> tuple[float, list[dict[str, Any]]] | None:
    positions = getattr(port, "positions", None) or {}
    values = list(positions.values()) if isinstance(positions, dict) else list(positions)
    raw_dates = [getattr(pos, "dt", day) for pos in values]
    if all(pos_dt == day for pos_dt in raw_dates):
        return float(port.cash), position_snapshots(port)
    # T+1 settlement may already have adjusted share counts. Prefer an exact
    # T0 snapshot when present; otherwise only align stale (< T) holdings on a copy.
    prior = session.manager.tracking_store.latest_daily(session.runtime.runtime_id, "actual")
    prior_date = str(prior.get("date") or "") if prior else ""
    day_text = day.isoformat()
    if prior and prior_date == day_text:
        raw_cash = prior.get("raw_cash")
        return float(raw_cash if raw_cash is not None else prior["cash"]), list(prior["positions"])
    if prior_date > day_text:
        return None
    if any(type(stamp) is not dt.date or stamp > day for stamp in raw_dates):
        return None
    # The broker returns Position dataclasses. Never advance the live account
    # or read a later day's factors while reconstructing a missed close.
    copied = {pos.asset: copy.copy(pos) for pos in values}
    if len(copied) != len(values) or roll_paper_positions(copied, day):
        return None
    return float(port.cash), position_snapshots(SimpleNamespace(positions=copied))


def _paper_view(session: StrategySession, day: dt.date) -> ShadowBroker | None:
    """Read the paper account on its closing basis without moving the service clock."""
    runtime = session.runtime
    port = getattr(runtime.broker, "port", runtime.broker)
    resolved = _resolve_paper_state(session, port, day)
    if resolved is None:
        return None
    cash, holdings = resolved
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
    previous = overnight_day(now)
    if previous is not None:
        now = close_moment(previous)
    elif now.time() < dt.time(15):
        return None
    return now if start <= now.date() <= end else None
