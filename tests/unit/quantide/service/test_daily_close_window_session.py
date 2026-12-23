"""Daily ``cheat_on_close`` uses the live close window and durable guard."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

import pytest

from quantide.data.sqlite import db
from quantide.service.sim_broker import PaperBroker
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


def test_daily_close_tick_skips_when_live_quotes_are_stale(tmp_path, monkeypatch) -> None:
    clock = Clock(at(14, 57))
    broker = Broker(clock)
    strategy = Strategy(broker)
    session, _ = make_session(tmp_path, clock, strategy)
    import quantide.service.quote_monitor as monitor

    monkeypatch.setattr(
        monitor.quote_monitor,
        "status",
        lambda: {"started": True, "last_received_at": at(14, 55)},
    )

    asyncio.run(session.tick(at(14, 57)))

    assert strategy.calls == []
    assert broker.calls == []


def test_daily_close_uses_real_paper_broker_and_persists_fill(tmp_path, monkeypatch) -> None:
    """The daily close path reaches the real order and matching boundaries."""

    class Market:
        def __init__(self, clock: Clock) -> None:
            self.clock = clock

        def set_interest(self, _owner, _symbols) -> None:
            return None

        def snapshot(self, symbols):
            now = self.clock.now()
            return {
                asset: SimpleNamespace(
                    price=10.0,
                    open=10.0,
                    high=10.0,
                    low=10.0,
                    volume=1_000_000.0,
                    amount=10_000_000.0,
                    ts=now,
                )
                for asset in symbols
            }

    class Strategy:
        def __init__(self, broker) -> None:
            self.broker = broker
            self.calls: list[dt.datetime] = []
            self._decision = None

        async def on_bar(self, now: dt.datetime) -> None:
            self.calls.append(now)
            await self.broker.buy("000001.SZ", 100, order_time=now)
            self._decision = {"status": "ready", "targets": ["000001.SZ"]}

    clock = Clock(at(14, 57))
    market = Market(clock)
    previous_db_path = db.db_path
    paper = None
    try:
        db.init(tmp_path / "paper-daily-close.db")
        tracking = TrackingStore(tmp_path / "tracking.db")
        tracking.ensure_run(
            RUNTIME_ID,
            "daily-close",
            start_date=DAY,
            fill_timing="cheat_on_close",
            bar_interval="1d",
        )
        paper = PaperBroker(
            portfolio_id="daily-close",
            principal=100_000,
            market_data=market,
            clock=clock,
            commission=0.0,
            min_commission=0.0,
        )
        strategy = Strategy(paper)
        manager = SimpleNamespace(
            tracking_store=tracking,
            _lock=threading.RLock(),
            _runtime=SimpleNamespace(clock=clock),
            _runtime_specs={RUNTIME_ID: {}},
            _save_specs=lambda: None,
            _sync_strategy_data_alarm=lambda *_args, **_kwargs: None,
        )
        runtime = SimpleNamespace(
            runtime_id=RUNTIME_ID,
            portfolio_id="daily-close",
            strategy_id="daily",
            symbols=["000001.SZ"],
            config={"bar_interval": "1d", "fill_mode": "cheat_on_close"},
            broker=paper,
        )
        session = StrategySession(
            manager,
            runtime,
            strategy,
            [],
            paper,
            "1d",
            "cheat_on_close",
            (None, None),
            clock=clock,
        )
        import quantide.service.quote_monitor as monitor

        monkeypatch.setattr(
            monitor.quote_monitor,
            "status",
            lambda: {"started": True, "last_received_at": at(14, 57)},
        )

        asyncio.run(session.tick(at(14, 57)))

        assert strategy.calls == [at(14, 57)]
        orders = db.orders_all("daily-close")
        assert orders.height == 1
        assert orders["tm"][0].replace(tzinfo=None) == at(14, 57)
        assert db.trades_all("daily-close").is_empty()

        paper.on_quote({"000001.SZ": {"lastPrice": 10.0, "volume": 1_000_000.0}})
        trades = db.trades_all("daily-close")
        assert trades.height == 1
        assert trades["asset"][0] == "000001.SZ"
        assert trades["price"][0] == pytest.approx(10.0)
    finally:
        if paper is not None:
            paper.close()
        db.close()
        if previous_db_path:
            db.init(previous_db_path)
