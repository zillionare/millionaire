"""Daily ``cheat_on_close`` uses the live close window and durable guard."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_tracking import TrackingStore

DAY = dt.date(2024, 1, 2)
RUNTIME_ID = "paper:daily-close"


def at(hour: int, minute: int, second: int = 0) -> dt.datetime:
    return dt.datetime.combine(DAY, dt.time(hour, minute, second))


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self.value = now

    def now(self) -> dt.datetime:
        return self.value


class Broker:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.calls: list[tuple[dt.datetime, dt.datetime | None]] = []
        self.positions = {}
        self.asset = SimpleNamespace(total=100_000.0, cash=100_000.0, market_value=0.0)
        self.trades = []

    def query_trades(self):
        return []

    async def buy(self, asset: str, shares: int, order_time=None, **kwargs):
        del asset, shares, kwargs
        self.calls.append((self.clock.now(), order_time))
        return SimpleNamespace(qt_oid="daily-order", trades=[])


class Strategy:
    def __init__(self, broker: Broker, *, cross_close: bool = False) -> None:
        self.broker = broker
        self.cross_close = cross_close
        self.calls: list[dt.datetime] = []
        self._decision = None

    async def on_bar(self, now: dt.datetime) -> None:
        self.calls.append(now)
        self._decision = {
            "signal_date": DAY.isoformat(),
            "status": "ready",
            "candidates": [{"asset": "000001.SZ", "rank": 1, "score": 1.0}],
            "targets": ["000001.SZ"],
        }
        if self.cross_close:
            self.broker.clock.value = at(15, 0, 1)
        await self.broker.buy("000001.SZ", 100, order_time=now)


def make_session(tmp_path, clock: Clock, strategy: Strategy) -> tuple[StrategySession, TrackingStore]:
    tracking = TrackingStore(tmp_path / "daily-close.db")
    manager = SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime=SimpleNamespace(clock=clock),
        _runtime_specs={RUNTIME_ID: {}},
        _save_specs=lambda: None,
    )
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id="daily-close",
        strategy_id="daily",
        config={"bar_interval": "1d", "fill_mode": "cheat_on_close", "cheat_on_close_lead_minutes": 3},
        broker=strategy.broker,
    )
    session = StrategySession(
        manager,
        runtime,
        strategy,
        [],
        strategy.broker,
        "1d",
        "cheat_on_close",
        (None, None),
        clock=clock,
    )
    return session, tracking


def test_daily_close_submits_once_inside_live_window(tmp_path) -> None:
    clock = Clock(at(14, 57))
    broker = Broker(clock)
    strategy = Strategy(broker)
    session, tracking = make_session(tmp_path, clock, strategy)

    asyncio.run(session._daily_close_window_signal(at(14, 57)))
    asyncio.run(session._daily_close_window_signal(at(14, 58)))

    assert strategy.calls == [at(14, 57)]
    assert broker.calls == [(at(14, 57), at(14, 57))]
    assert session.close_day == DAY
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None and claim["status"] == "completed"


def test_daily_close_refuses_submission_that_crosses_close(tmp_path) -> None:
    clock = Clock(at(14, 59, 59))
    broker = Broker(clock)
    strategy = Strategy(broker, cross_close=True)
    session, tracking = make_session(tmp_path, clock, strategy)

    asyncio.run(session._daily_close_window_signal(at(14, 59, 59)))

    assert broker.calls == []
    claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
    assert claim is not None and claim["status"] == "completed"
    assert "未下传" in claim["detail"]


def test_daily_close_after_window_does_not_submit(tmp_path) -> None:
    clock = Clock(at(15, 0))
    broker = Broker(clock)
    strategy = Strategy(broker)
    session, tracking = make_session(tmp_path, clock, strategy)

    asyncio.run(session._daily_close_window_signal(at(15, 0)))

    assert strategy.calls == []
    assert broker.calls == []
    assert session.close_day == DAY
    assert tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat()) is None
