"""StrategySession 30m close-window scheduling (AC-6001).

The live/paper 30m ``cheat_on_close`` decision must run once inside
``[close − n, close)`` at the tick's actual instant, not at the closed 15:00
bucket.  Repeat ticks, a restart and the ordinary 15:00 closed tick must not
re-send it or invent a ``failed`` signal.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

import pytest

from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    READY,
    store_for,
)
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text

RUNTIME_ID = "paper:p1"
DAY = dt.date(2024, 1, 2)
CLOSE = dt.datetime.combine(DAY, dt.time(15, 0))
SLOT = bar_slot_text(CLOSE)


def _at(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime.combine(DAY, dt.time(hour, minute, second))


def _completed(now: dt.datetime) -> dt.datetime | None:
    """Return the latest closed 30m bar for a session tick (14:57 still sees 14:30)."""
    if now.time() < dt.time(10, 0):
        return None
    if now >= CLOSE:
        return CLOSE
    # Session slots: 10:00, 10:30, 11:00, 11:30, 13:30, 14:00, 14:30, 15:00.
    slots = [(10, 0), (10, 30), (11, 0), (11, 30), (13, 30), (14, 0), (14, 30)]
    latest = None
    for hour, minute in slots:
        candidate = _at(hour, minute)
        if candidate <= now:
            latest = candidate
    return latest


class _Broker:
    def __init__(self) -> None:
        self.asset = SimpleNamespace(total=10_000.0, cash=10_000.0, market_value=0.0)
        self.positions: dict[str, object] = {}
        self.trades: list[object] = []

    def query_trades(self) -> list[object]:
        return list(self.trades)

    async def buy(self, asset: str, shares: int, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(qt_oid="test-order", trades=[])


class _CloseStrategy:
    """Publishes whatever status the test sets and records the callback time."""

    _model_ref = "close-model"

    def __init__(self) -> None:
        self.broker = _Broker()
        self._decision: dict[str, object] | None = None
        self.status = READY
        self.calls: list[dt.datetime] = []
        self.orders: list[dt.datetime] = []
        #: When true, an order call is attempted before the published status.
        self.order_before_decision = False

    async def on_bar(self, tm: dt.datetime) -> None:
        self.calls.append(tm)
        if self.order_before_decision:
            await self.broker.buy("000001.SZ", 100, order_time=tm)
            self.orders.append(tm)
        self._decision = {
            "signal_date": tm.date().isoformat(),
            "status": self.status,
            "candidates": [],
            "targets": [],
        }


class _Clock:
    """Fixed market clock the test advances with each scheduler tick."""

    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set_now(self, moment: dt.datetime) -> None:
        self._now = moment


def _manager(tracking: TrackingStore) -> SimpleNamespace:
    intents: list[dt.datetime] = []

    async def _process(_runtime_id: str, now: dt.datetime) -> int:
        intents.append(now)
        return 0

    clock = _Clock(_at(14, 57))
    return SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime=SimpleNamespace(clock=clock),
        _runtime_specs={RUNTIME_ID: {}},
        _latest_completed_30m_bar=_completed,
        process_next_open_30m_intents=_process,
        _save_specs=lambda: None,
        intents=intents,
    )


class _BarProxy:
    """Minimal next-open bar proxy; the test strategy only records its call."""

    def __init__(self, broker: object, **_boundary: object) -> None:
        self.broker = broker


def _session(
    manager: SimpleNamespace,
    strategy: _CloseStrategy | None = None,
    *,
    timing: str = "cheat_on_close",
    bar_proxy: object = None,
) -> tuple[StrategySession, _CloseStrategy]:
    strategy = strategy or _CloseStrategy()
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
    )
    session = StrategySession(
        manager,
        runtime,
        strategy,
        [],
        strategy.broker,
        "30m",
        timing,
        (None, bar_proxy),
        clock=manager._runtime.clock,
    )
    return session, strategy


@pytest.fixture
def tracking(tmp_path) -> TrackingStore:
    return TrackingStore(tmp_path / "close-window.db")


def _tick(session: StrategySession, moment: dt.datetime) -> None:
    # A fixed market clock: each scheduler tick is the current trading instant.
    session.manager._runtime.clock.set_now(moment)
    asyncio.run(session._minute_signal(moment))


def _signal(tracking: TrackingStore):
    return store_for(tracking.path).get(RUNTIME_ID, source=ACTUAL, slot=SLOT, bar_interval="30m")


def test_close_window_decides_once_at_the_actual_tick(tracking) -> None:
    """14:57 through 14:59 only call on_bar once, with the real tick time."""
    manager = _manager(tracking)
    session, strategy = _session(manager)

    _tick(session, _at(14, 57))
    _tick(session, _at(14, 57, 30))
    _tick(session, _at(14, 58))
    _tick(session, _at(14, 59))

    assert strategy.calls == [_at(14, 57)]
    assert session.close_day == DAY
    assert manager._runtime_specs[RUNTIME_ID]["last_close_decision_date"] == DAY.isoformat()
    signal = _signal(tracking)
    assert signal is not None and signal.status == READY
    # The decision fact belongs to the would-be 15:00 slot.
    assert signal.slot == SLOT


def test_a_late_first_tick_reads_and_orders_at_that_instant(tracking) -> None:
    """A scheduler that first fires at 14:58 uses 14:58, never the 14:57 plan."""
    session, strategy = _session(_manager(tracking))

    _tick(session, _at(14, 58))

    assert strategy.calls == [_at(14, 58)]
    assert session.close_day == DAY


def test_a_restart_does_not_re_run_the_decided_day(tracking) -> None:
    """The persisted close day keeps a restarted instance from re-sending."""
    manager = _manager(tracking)
    first, first_strategy = _session(manager)
    _tick(first, _at(14, 57))
    assert first_strategy.calls == [_at(14, 57)]

    restarted, restarted_strategy = _session(manager)
    assert restarted.close_day == DAY
    _tick(restarted, _at(14, 58))
    _tick(restarted, CLOSE)

    assert restarted_strategy.calls == []
    assert _signal(tracking).status == READY


def test_a_terminal_signal_alone_blocks_a_restart(tracking) -> None:
    """A terminal signal is a second barrier when the day marker was not saved."""
    manager = _manager(tracking)
    first, _ = _session(manager)
    _tick(first, _at(14, 57))
    manager._runtime_specs[RUNTIME_ID].clear()

    restarted, restarted_strategy = _session(manager)
    assert restarted.close_day is None
    _tick(restarted, _at(14, 58))

    assert restarted_strategy.calls == []
    assert restarted.close_day == DAY


def test_the_normal_1500_tick_does_not_re_send_or_record_failed(tracking) -> None:
    """The closed 15:00 bucket after a decision keeps the ready signal."""
    session, strategy = _session(_manager(tracking))
    _tick(session, _at(14, 57))
    before = _signal(tracking)
    assert before is not None and before.status == READY

    _tick(session, CLOSE)
    _tick(session, _at(15, 1))

    assert strategy.calls == [_at(14, 57)]
    after = _signal(tracking)
    assert after is not None and after.status == READY
    # The close decision's factual snapshot is not rewritten (which would drop
    # any fills already recorded with it).
    bar = tracking.get_bar(RUNTIME_ID, SLOT, source="actual")
    assert bar is not None


def test_a_missed_window_is_explicit_and_never_fabricates_failed(tracking) -> None:
    """First tick at/after 15:00: no read, no order, no failed signal."""
    manager = _manager(tracking)
    session, strategy = _session(manager)

    _tick(session, CLOSE)
    _tick(session, _at(15, 1))

    assert strategy.calls == []
    assert session.close_day == DAY
    assert _signal(tracking) is None
    # The factual post-close account snapshot still exists.
    assert tracking.get_bar(RUNTIME_ID, SLOT, source="actual") is not None


def test_a_retryable_window_retries_inside_the_window(tracking) -> None:
    """awaiting_data at 14:57 may be retried at 14:58 with fresher data."""
    session, strategy = _session(_manager(tracking))
    strategy.status = AWAITING_DATA
    _tick(session, _at(14, 57))
    assert strategy.calls == [_at(14, 57)]
    assert session.close_day is None

    strategy.status = READY
    _tick(session, _at(14, 58))

    assert strategy.calls == [_at(14, 57), _at(14, 58)]
    assert session.close_day == DAY
    assert _signal(tracking).status == READY


def test_awaiting_data_after_an_order_attempt_is_never_retried(tracking) -> None:
    """An order call already happened, so awaiting_data must not release a retry."""
    session, strategy = _session(_manager(tracking))
    strategy.status = AWAITING_DATA
    strategy.order_before_decision = True

    _tick(session, _at(14, 57))

    assert strategy.orders == [_at(14, 57)]
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert claim["status"] == "needs_reconciliation"
    assert claim["order_attempted"] is True
    assert session.close_day == DAY

    # The next in-window tick and a restart both refuse to submit again.
    _tick(session, _at(14, 58))
    restarted, restarted_strategy = _session(_manager(tracking))
    _tick(restarted, _at(14, 58))
    assert strategy.orders == [_at(14, 57)]
    assert restarted_strategy.orders == []
    assert restarted_strategy.calls == []
    assert tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())["status"] == (
        "needs_reconciliation"
    )


def test_an_unpersistable_claim_never_reaches_the_broker(tracking) -> None:
    """If the barrier cannot be written, the strategy must not be called."""
    session, strategy = _session(_manager(tracking))

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("disk full")

    tracking.claim_close_window = _fail  # type: ignore[method-assign]

    _tick(session, _at(14, 57))

    assert strategy.calls == []
    assert strategy.orders == []
    assert session.close_day is None


def test_a_terminal_signal_concludes_a_crashed_claim(tracking) -> None:
    """A crash after the signal but before the claim finish is not uncertain."""
    session, strategy = _session(_manager(tracking))

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated crash window")

    tracking.finish_close_window = _fail  # type: ignore[method-assign]
    _tick(session, _at(14, 57))

    assert strategy.orders == []
    assert _signal(tracking).status == READY
    assert tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())["status"] == "claimed"
    # The next process has a working store again; only the durable state survives.
    del tracking.finish_close_window

    restarted, restarted_strategy = _session(_manager(tracking))
    _tick(restarted, _at(14, 58))

    assert restarted_strategy.calls == []
    assert restarted.close_day == DAY
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None and claim["status"] == "completed"
    assert claim["detail"] == ""


def test_a_reconciled_claim_self_heals_once_a_terminal_signal_exists(tracking) -> None:
    """A later terminal signal proves the decision finished; stop blocking."""
    day = DAY.isoformat()
    tracking.claim_close_window(RUNTIME_ID, day, slot=SLOT)
    tracking.finish_close_window(RUNTIME_ID, day, status="needs_reconciliation", detail="unknown")
    store_for(tracking.path).record(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        source=ACTUAL,
        slot=SLOT,
        signal_date=day,
        status=READY,
        bar_interval="30m",
    )
    session, strategy = _session(_manager(tracking))

    _tick(session, _at(14, 58))

    assert strategy.calls == []
    assert session.close_day == DAY
    assert tracking.get_close_window_claim(RUNTIME_ID, day)["status"] == "completed"


def test_an_unpersistable_attempt_marker_never_reaches_the_broker(tracking) -> None:
    """If the pre-submit attempt marker cannot be written, refuse the order."""
    session, strategy = _session(_manager(tracking))
    strategy.order_before_decision = True
    tracking.mark_close_window_order_attempt = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: False
    )

    with pytest.raises(RuntimeError, match="拒绝下单"):
        _tick(session, _at(14, 57))

    assert strategy.orders == []
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert claim["status"] == "no_order"
    assert claim["order_attempted"] is False


def test_a_claimed_day_without_outcome_blocks_a_restart(tracking) -> None:
    """A durable claim with no recorded outcome is reconciled, never resent."""
    assert tracking.claim_close_window(RUNTIME_ID, DAY.isoformat(), slot=SLOT) is not None
    manager = _manager(tracking)
    session, strategy = _session(manager)

    _tick(session, _at(14, 58))

    assert strategy.calls == []
    assert session.close_day == DAY
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None and claim["status"] == "needs_reconciliation"
    assert "对账" in str(claim["detail"])


def test_the_forming_bar_does_not_advance_shadow_replay(tracking, calendar) -> None:
    """Deciding at 14:57 must not replay the still-forming 15:00 bucket."""
    from quantide.service.shadow_intraday import latest_closed_session_slot

    _ = calendar
    session, strategy = _session(_manager(tracking))
    _tick(session, _at(14, 57))

    assert strategy.calls == [_at(14, 57)]
    assert latest_closed_session_slot(_at(14, 57)) == _at(14, 30)
    assert tracking.get_bar(RUNTIME_ID, SLOT, source="dry_run") is None


def test_next_open_still_uses_the_closed_bar_path(tracking) -> None:
    """next_open never takes the close-window branch; it waits for closed bars."""
    manager = _manager(tracking)
    session, strategy = _session(manager, timing="next_open", bar_proxy=_BarProxy)

    _tick(session, _at(14, 57))
    # next_open decides on the last closed bar, not on a close-window tick.
    assert strategy.calls == [_at(14, 30)]
    assert session.close_day is None

    _tick(session, CLOSE)
    assert strategy.calls == [_at(14, 30), CLOSE]
