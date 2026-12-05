"""AC-6001: the close window is re-checked at the broker delegation boundary.

The scheduler tick can start at 14:59:59 and finish computing after 15:00.
A tick-time check cannot protect the actual submission, so the broker proxy
must read the injectable trading clock again immediately before delegating.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

import pytest

from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import store_for
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text

RUNTIME_ID = "paper:p1"
DAY = dt.date(2024, 1, 2)
SLOT = dt.datetime.combine(DAY, dt.time(15, 0))


def _at(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime.combine(DAY, dt.time(hour, minute, second))


def _completed(now: dt.datetime) -> dt.datetime | None:
    if now.time() < dt.time(10, 0):
        return None
    if now >= SLOT:
        return SLOT
    slots = [(10, 0), (10, 30), (11, 0), (11, 30), (13, 30), (14, 0), (14, 30)]
    latest = None
    for hour, minute in slots:
        candidate = _at(hour, minute)
        if candidate <= now:
            latest = candidate
    return latest


class _Clock:
    """Isolated controllable trading clock: the test decides the submit instant."""

    def __init__(self, now: dt.datetime, *, fail: bool = False) -> None:
        self._now = now
        self._fail = fail

    def now(self) -> dt.datetime:
        if self._fail:
            raise RuntimeError("clock unavailable")
        return self._now

    def set_now(self, moment: dt.datetime) -> None:
        self._now = moment


class _Broker:
    """Mock broker whose calls are the only submission oracle."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.calls: list[tuple[dt.datetime, dt.datetime]] = []
        self.asset = SimpleNamespace(total=10_000.0, cash=10_000.0, market_value=0.0)
        self.positions: dict[str, object] = {}
        self.trades: list[object] = []

    def query_trades(self) -> list[object]:
        return list(self.trades)

    async def buy(
        self, asset: str, shares: int, price: float = 0, order_time=None, **_kwargs: object
    ) -> SimpleNamespace:
        self.calls.append((self.clock.now(), order_time))
        return SimpleNamespace(qt_oid="test-order", trades=[])


class _Strategy:
    _model_ref = "close-model"

    def __init__(self, broker: _Broker, clock: _Clock, submit_at: dt.datetime | None) -> None:
        self.broker = broker
        self.clock = clock
        self.submit_at = submit_at
        self.calls: list[dt.datetime] = []
        self._decision: dict[str, object] | None = None

    async def on_bar(self, tm: dt.datetime) -> None:
        self.calls.append(tm)
        # The real strategy publishes its decision before it submits; do the
        # same so the test covers an already-durable ``ready`` record.
        self._decision = {
            "signal_date": tm.date().isoformat(),
            "status": "ready",
            "order_time": tm.isoformat(),
            "candidates": [{"asset": "000001.SZ", "rank": 1, "score": 1.0}],
            "targets": ["000001.SZ"],
        }
        if self.submit_at is not None:
            # Long computation: the wall clock moves past the close before the
            # strategy reaches its broker call.
            self.clock.set_now(self.submit_at)
        await self.broker.buy("000001.SZ", 100, order_time=tm)


def _manager(tracking: TrackingStore, clock: _Clock) -> SimpleNamespace:
    return SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime=SimpleNamespace(clock=clock),
        _runtime_specs={RUNTIME_ID: {}},
        _latest_completed_30m_bar=_completed,
        process_next_open_30m_intents=None,
        _save_specs=lambda: None,
    )


def _session(
    tracking: TrackingStore, clock: _Clock, *, submit_at: dt.datetime | None
) -> tuple[StrategySession, _Strategy, _Broker]:
    broker = _Broker(clock)
    strategy = _Strategy(broker, clock, submit_at)
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
    )
    session = StrategySession(
        _manager(tracking, clock),
        runtime,
        strategy,
        [],
        broker,
        "30m",
        "cheat_on_close",
        (None, None),
        clock=clock,
    )
    return session, strategy, broker


@pytest.fixture
def tracking(tmp_path) -> TrackingStore:
    return TrackingStore(tmp_path / "submit-deadline.db")


def test_a_delegation_after_the_close_never_reaches_the_broker(tracking) -> None:
    """14:59:59 callback, 15:00:01 real submit: the mock broker must see 0 calls."""
    clock = _Clock(_at(14, 59, 59))
    session, strategy, broker = _session(tracking, clock, submit_at=_at(15, 0, 1))

    asyncio.run(session._minute_signal(_at(14, 59, 59)))

    assert strategy.calls == [_at(14, 59, 59)]
    assert broker.calls == []
    assert session.close_day == DAY
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert claim["status"] == "completed"
    assert "未下传" in claim["detail"]
    assert "15:00:01" in claim["detail"]
    # A proven non-submission never fabricates a filled close snapshot.
    assert tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT), source="actual") is None


def test_a_delegation_on_the_next_day_never_reaches_the_broker(tracking) -> None:
    """A clock that crossed midnight is a different trading day: refuse."""
    clock = _Clock(_at(14, 59, 59))
    session, _, broker = _session(tracking, clock, submit_at=dt.datetime(2024, 1, 3, 9, 31))

    asyncio.run(session._minute_signal(_at(14, 59, 59)))

    assert broker.calls == []
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None and "未下传" in claim["detail"]


def test_an_unreadable_clock_never_reaches_the_broker(tracking) -> None:
    """Untrusted time is not a licence to submit: refuse and record the miss."""
    clock = _Clock(_at(14, 59, 59), fail=True)
    session, _, broker = _session(tracking, clock, submit_at=None)

    asyncio.run(session._minute_signal(_at(14, 59, 59)))

    assert broker.calls == []
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert "未下传" in claim["detail"]
    assert "交易时钟不可用" in claim["detail"]
    assert tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT), source="actual") is None


def test_a_swallowed_boundary_refusal_is_still_never_a_completion(tracking) -> None:
    """A strategy that hides the refusal must not look like a normal completion."""

    class _SwallowingStrategy(_Strategy):
        async def on_bar(self, tm: dt.datetime) -> None:
            self.calls.append(tm)
            self._decision = {
                "signal_date": tm.date().isoformat(),
                "status": "ready",
                "candidates": [{"asset": "000001.SZ", "rank": 1, "score": 1.0}],
                "targets": ["000001.SZ"],
            }
            self.clock.set_now(_at(15, 0, 1))
            try:
                await self.broker.buy("000001.SZ", 100, order_time=tm)
            except RuntimeError:
                return

    clock = _Clock(_at(14, 59, 59))
    broker = _Broker(clock)
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
    )
    session = StrategySession(
        _manager(tracking, clock),
        runtime,
        _SwallowingStrategy(broker, clock, submit_at=None),
        [],
        broker,
        "30m",
        "cheat_on_close",
        (None, None),
        clock=clock,
    )

    asyncio.run(session._minute_signal(_at(14, 59, 59)))

    assert broker.calls == []
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert "未下传" in claim["detail"]


def test_a_delegation_still_inside_the_window_reaches_the_broker_once(tracking) -> None:
    """14:59:59 callback and submit instant: exactly one delegated order."""
    clock = _Clock(_at(14, 59, 59))
    session, strategy, broker = _session(tracking, clock, submit_at=None)

    asyncio.run(session._minute_signal(_at(14, 59, 59)))

    assert strategy.calls == [_at(14, 59, 59)]
    # The actual submit instant is verified and stamped on the order.
    assert broker.calls == [(_at(14, 59, 59), _at(14, 59, 59))]
    assert session.close_day == DAY


def test_missing_trading_clock_never_reaches_the_broker(tracking) -> None:
    """No injected clock and no RuntimeContext.clock: refuse, don't freeze time."""
    callback = _at(14, 59, 59)
    broker = _Broker(_Clock(callback))
    strategy = _Strategy(broker, _Clock(callback), submit_at=None)
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
    )
    manager = SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime=SimpleNamespace(),  # neither now() nor a usable clock
        _runtime_specs={RUNTIME_ID: {}},
        _latest_completed_30m_bar=_completed,
        process_next_open_30m_intents=None,
        _save_specs=lambda: None,
    )
    session = StrategySession(
        manager,
        runtime,
        strategy,
        [],
        broker,
        "30m",
        "cheat_on_close",
        (None, None),
    )

    asyncio.run(session._minute_signal(callback))

    assert broker.calls == []
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert claim["status"] == "completed"
    assert "未下传" in claim["detail"]
    assert "交易时钟" in claim["detail"]
    # The market cutoff is the 15:00 slot; no snapshot is fabricated for it.
    assert tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT), source="actual") is None


def test_an_in_window_delegation_stamps_the_actual_submit_instant(tracking) -> None:
    """14:59:57 callback, 14:59:58 submit: order_time is the verified instant."""
    clock = _Clock(_at(14, 59, 57))
    session, strategy, broker = _session(tracking, clock, submit_at=_at(14, 59, 58))

    asyncio.run(session._minute_signal(_at(14, 59, 57)))

    # The callback and planned decision time stay 14:59:57.
    assert strategy.calls == [_at(14, 59, 57)]
    assert strategy._decision is not None
    assert strategy._decision["order_time"] == _at(14, 59, 57).isoformat()
    # The real broker parameter carries the verified submit instant.
    assert broker.calls == [(_at(14, 59, 58), _at(14, 59, 58))]
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None and claim["status"] == "completed"
    # The data cutoff is still the 15:00 close slot, not the delegation instant.
    signal = store_for(tracking.path).get(
        RUNTIME_ID,
        source="actual",
        slot=bar_slot_text(SLOT),
        bar_interval="30m",
    )
    assert signal is not None and signal.signal_date == DAY.isoformat()


def test_a_later_refusal_after_an_earlier_order_stays_unknown(tmp_path) -> None:
    """First order left at 14:59:58; a second refused later is not 'nothing sent'."""
    tracking = TrackingStore(tmp_path / "multi-order.db")
    clock = _Clock(_at(14, 59, 57))

    class _TwoOrders(_Strategy):
        async def on_bar(self, tm: dt.datetime) -> None:
            self.calls.append(tm)
            self._decision = {
                "signal_date": tm.date().isoformat(),
                "status": "ready",
                "candidates": [{"asset": "000001.SZ", "rank": 1, "score": 1.0}],
                "targets": ["000001.SZ", "000002.SZ"],
            }
            self.clock.set_now(_at(14, 59, 58))
            await self.broker.buy("000001.SZ", 100, order_time=tm)
            self.clock.set_now(_at(15, 0, 1))
            await self.broker.buy("000002.SZ", 100, order_time=tm)

    broker = _Broker(clock)
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="p1",
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
    )
    session = StrategySession(
        _manager(tracking, clock),
        runtime,
        _TwoOrders(broker, clock, submit_at=None),
        [],
        broker,
        "30m",
        "cheat_on_close",
        (None, None),
        clock=clock,
    )

    asyncio.run(session._minute_signal(_at(14, 59, 57)))

    # The first order carries its own verified submit instant; the second never
    # reaches the broker, and the claim cannot claim the whole batch was unsent.
    assert broker.calls == [(_at(14, 59, 58), _at(14, 59, 58))]
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None
    assert claim["status"] == "needs_reconciliation"
    assert "已有 1 笔下传" in claim["detail"]


def test_a_real_paper_order_records_the_actual_submit_instant(tmp_path) -> None:
    """The real PaperBroker order row is stamped with the verified instant."""
    from quantide.data.sqlite import db
    from quantide.service.sim_broker import PaperBroker

    db.init(tmp_path / "paper-orders.db")
    paper = PaperBroker(portfolio_id="paper-submit-instant", principal=100_000)
    try:
        tracking = TrackingStore(tmp_path / "paper-tracking.db")
        clock = _Clock(_at(14, 59, 57))
        strategy = _Strategy(paper, clock, submit_at=_at(14, 59, 58))
        runtime = SimpleNamespace(
            runtime_id=RUNTIME_ID,
            portfolio_id="p1",
            strategy_id="s1",
            config={"cheat_on_close_lead_minutes": 3},
        )
        session = StrategySession(
            _manager(tracking, clock),
            runtime,
            strategy,
            [],
            paper,
            "30m",
            "cheat_on_close",
            (None, None),
            clock=clock,
        )

        asyncio.run(session._minute_signal(_at(14, 59, 57)))

        orders = db.orders_all(portfolio_id="paper-submit-instant")
        assert orders.height == 1
        # paper_orders stores the ``order_time`` argument as the order's ``tm``.
        assert orders.row(0, named=True)["tm"] == _at(14, 59, 58)
    finally:
        paper.close()
