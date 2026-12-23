"""Release gate for the real queue, asynchronous quote bus, account handle and shadow."""

import asyncio
import datetime as dt
from threading import Event
from types import SimpleNamespace as NS

import polars as pl
import pytest

from quantide.core.enums import Topics
from quantide.core.message import msg_hub
from quantide.core.runtime.adapter_registry import AdapterRegistry
from quantide.data.sqlite import db
from quantide.providers.extensions import publish_quotes
from quantide.service import shadow_broker, strategy_runtime, strategy_tasks
from quantide.service.discovery import strategy_loader
from quantide.service.maintenance import snapshot_accounts
from quantide.service.market_data_hub import MarketDataHub
from quantide.service.registry import BrokerRegistry
from quantide.service.runtime_models import StrategyRuntime
from quantide.service.strategy_tracking import TrackingStore
from quantide.strategies.example.dual_ma import DualMAStrategy

T = dt.date(2024, 1, 2)
NEXT = dt.date(2024, 1, 3)
SYMBOL = "600519.SH"


class BuyOnce(DualMAStrategy):
    async def on_bar(self, tm):
        if tm.date() == T:
            await self.broker.buy_amount(self.symbol, 10000, order_time=tm)


@pytest.mark.e2e
@pytest.mark.e2e_paper
@pytest.mark.release_gate
def test_next_open_across_two_sessions(tmp_path, monkeypatch):
    now = dt.datetime.combine(T, dt.time(18, 45))
    ready = {T}

    def get_bars(start, end, **kwargs):
        if start not in ready:
            return pl.DataFrame()
        return pl.DataFrame(
            [
                dict(
                    asset=SYMBOL,
                    date=start,
                    open=10.0,
                    close=10.5,
                    volume=100.0,
                    up_limit=11.0,
                    down_limit=9.0,
                )
            ]
        )

    monkeypatch.setattr(shadow_broker, "daily_bars", NS(get_bars_in_range=get_bars))
    monkeypatch.setattr("quantide.service.sim_broker.market_now", lambda: now)
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"BuyOnce": BuyOnce})
    monkeypatch.setattr(
        strategy_tasks.calendar, "day_shift", lambda day, n: day + dt.timedelta(days=n)
    )
    db.init(tmp_path / "account.db")
    store = TrackingStore(tmp_path / "tracking.db")
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    manager = strategy_runtime.StrategyRuntimeManager(store)
    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", manager)
    monkeypatch.setattr(
        manager, "_next_open_decision_day", lambda tm: T if tm.date() == T else None
    )
    registry = BrokerRegistry()
    monkeypatch.setattr(registry, "_brokers", {})
    monkeypatch.setattr(registry, "_default", None)
    manager._runtime = NS(registry=registry, adapters=AdapterRegistry())
    hub = MarketDataHub()
    hub.start()
    config = dict(symbol=SYMBOL, fill_mode="next_open", slippage=0.0)
    pid, handle = manager._create_paper_handle("BuyOnce", 100000, config, hub)
    rt = StrategyRuntime(
        "r",
        "paper",
        "BuyOnce",
        "s",
        pid,
        "sim",
        "running",
        config,
        principal=100000,
        symbols=manager._extract_symbols(config),
        broker=handle,
    )
    manager._strategy_runtimes["r"] = rt
    store.ensure_run("r", pid, start_date=T)
    jobs = strategy_tasks.StrategyTaskManager()
    monkeypatch.setattr(jobs, "_trading_day", lambda: now.date())
    jobs._init_shadow_state(rt)
    session = manager._prepare_session(rt, "1d")
    done = Event()

    def delivered(frame):
        if SYMBOL in frame:
            done.set()

    msg_hub.subscribe(Topics.QUOTES_ALL.value, delivered)
    try:
        asyncio.run(session.start())
        assert SYMBOL in hub.subscribed_symbols()
        asyncio.run(session.tick(now))
        jobs.run_eod("r")
        now = dt.datetime.combine(NEXT, dt.time(8, 30))
        jobs.run_morning("r")
        now = now.replace(hour=9, minute=30)
        jobs.run_next_open("r", now)
        assert len(store.list_next_open_intents()) == 2 and not handle.orders
        publish_quotes(
            {SYMBOL: dict(open=10, price=10, volume=100, ts=now)},
            {SYMBOL: dict(up_limit=11, down_limit=9)},
        )
        assert done.wait(5)
        asyncio.run(session.tick(now))
        jobs.run_next_open("r", now)
        assert len(handle.query_trades()) == 1
        assert handle.query_trades()[0].tm == now
        assert handle.positions[SYMBOL].avail == 0
        now = now.replace(hour=15, minute=0)
        done.clear()
        publish_quotes({SYMBOL: dict(open=10, price=10.5, volume=200, ts=now)})
        assert done.wait(5)
        assert "已保存 1 个账户" in snapshot_accounts()
        assert handle.positions[SYMBOL].avail == 900
        now = now.replace(hour=18, minute=45)
        jobs.run_eod("r")
        assert store.get_run("r")["gap_dates"] == [NEXT.isoformat()]
        ready.add(NEXT)
        jobs.run_eod("r")
        jobs.run_eod("r")
        shadow = store.latest_daily("r", "dry_run")
        actual = store.latest_daily("r", "actual")
        assert len(shadow["trades"]) == 1 and shadow["trades"][0]["price"] == 10
        assert shadow["nav"] == pytest.approx(actual["nav"])
        assert actual["nav"] == pytest.approx(db.get_asset(portfolio_id=pid).total)
        assert len(store.list_next_open_intents(status="processed")) == 2
    finally:
        msg_hub.unsubscribe(Topics.QUOTES_ALL.value, delivered)
        asyncio.run(session.stop())
        handle.port.close()
        hub.stop()
        db.close()
