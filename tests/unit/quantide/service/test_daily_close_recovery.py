"""Regressions for daily close reconciliation recovery and paper T+1 sell planning."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from quantide.core.enums import BrokerKind
from quantide.core.errors import InsufficientPosition
from quantide.core.runtime.port_broker import PortBackedBroker
from quantide.data.opening_factors import opening_factors
from quantide.data.sqlite import db
from quantide.service import session_factors, shadow_broker, strategy_tasks
from quantide.service.discovery import strategy_loader
from quantide.service.execution_clock import execution_clock
from quantide.service.market_data_hub import MarketDataHub
from quantide.service.paper_open import opening_print
from quantide.service.runtime_models import StrategyRuntime
from quantide.service.runtime_proxies import (
    NextOpenBarBrokerProxy,
    NextOpenBrokerProxy,
    StrategyBrokerProxy,
)
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_tasks import StrategyTaskManager
from quantide.service.strategy_tracking import TrackingStore
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

DAY = dt.date(2026, 12, 24)
NEXT = dt.date(2026, 12, 25)
OLD_ASSET = "600000.SH"
NEW_ASSET = "000001.SZ"
RESTING_ASSET = "000002.SZ"
RID = "paper:p1:s1"


def _isolate_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        strategy_tasks.calendar,
        "is_trade_day",
        lambda value: (value.date() if isinstance(value, dt.datetime) else value) in {DAY, NEXT},
    )
    monkeypatch.setattr(
        strategy_tasks.calendar,
        "day_shift",
        lambda value, n: NEXT if n > 0 else DAY,
    )
    monkeypatch.setattr(
        "quantide.service.runtime_proxies.calendar.day_shift",
        lambda value, n: NEXT if n > 0 else DAY,
    )
    monkeypatch.setattr(execution_clock, "is_trading_day", lambda day: day in {DAY, NEXT})


def _daily_frame(day: dt.date) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {
                "asset": OLD_ASSET,
                "date": day,
                "open": 10.0,
                "high": 11.2,
                "low": 9.8,
                "close": 11.0,
                "volume": 1_000_000.0,
                "up_limit": 12.0,
                "down_limit": 8.0,
                "adjust": 1.0,
            }
        ]
    )


def _seed_quotes(
    hub: MarketDataHub,
    paper: PaperBroker,
    stamp: dt.datetime,
    quotes: dict[str, dict[str, float]],
    limits: dict[str, dict[str, float]],
) -> dict[str, dict[str, object]]:
    dated_quotes: dict[str, dict[str, object]] = {
        asset: {**payload, "ts": stamp} for asset, payload in quotes.items()
    }
    hub._on_limits(limits)
    paper.on_limit(limits)
    hub._on_quotes(dated_quotes)
    return dated_quotes


def _paper_stack(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    principal: float = 100_000.0,
    start: dt.datetime,
    portfolio_id: str = "p1",
) -> tuple[PaperBroker, PortBackedBroker, MarketDataHub, TrackingStore, SimpleNamespace]:
    clock = SimpleNamespace(current=start)
    monkeypatch.setattr("quantide.service.sim_broker.market_now", lambda: clock.current)
    monkeypatch.setattr(opening_factors, "_root", tmp_path / "factors")
    monkeypatch.setattr(opening_factors, "_cache", {})
    monkeypatch.setattr(
        session_factors.daily_bars,
        "get_close_adjust_factor",
        lambda *args, **kwargs: pl.DataFrame(),
    )
    db.init(tmp_path / "paper.db")
    store = TrackingStore(tmp_path / "tracking.db")
    hub = MarketDataHub()
    paper = PaperBroker.create(
        portfolio_id=portfolio_id,
        portfolio_name="paper-test",
        principal=principal,
        commission=0.0,
        stamp_tax=0.0,
        transfer_fee=0.0,
        min_commission=0.0,
        slippage=0.0,
        market_data=hub,
    )
    paper.set_clock(start)
    handle = PortBackedBroker(
        port=paper,
        portfolio_id=portfolio_id,
        kind=BrokerKind.SIMULATION,
        portfolio_name="paper-test",
        status=True,
        is_connected=True,
    )
    return paper, handle, hub, store, clock


@pytest.mark.parametrize("failure", ["factors_not_ready", "asset_error", "no_broker"])
def test_run_eod_snapshot_failure_does_not_double_reconcile_actual_cash(
    tmp_path, monkeypatch, failure
):
    class _DemoStrategy:
        def __init__(self, broker, config):
            self.broker = broker

        async def init(self):
            return None

        async def on_bar(self, tm):
            if tm.date() == DAY:
                await self.broker.buy(OLD_ASSET, 100, order_time=tm)

    _isolate_calendar(monkeypatch)
    monkeypatch.setattr(strategy_tasks, "msg_hub", Mock())
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"Demo": _DemoStrategy})
    monkeypatch.setattr(
        shadow_broker.daily_bars, "get_bars_in_range", lambda s, e, **kw: _daily_frame(s)
    )
    monkeypatch.setattr(
        strategy_tasks,
        "_close_bars",
        lambda day, assets: {OLD_ASSET: {"open": 10.0, "close": 11.0}},
    )
    recorded = Mock()
    monkeypatch.setattr(strategy_tasks, "_record_close_event", recorded)

    start = dt.datetime.combine(DAY, dt.time(9, 30))
    paper, handle, hub, store, clock = _paper_stack(tmp_path, monkeypatch, start=start)
    try:
        monkeypatch.setattr(strategy_tasks, "tracking_store", store)
        monkeypatch.setattr("quantide.service.runtime_proxies.tracking_store", store)
        dated = _seed_quotes(
            hub,
            paper,
            start,
            {OLD_ASSET: {"price": 10.2, "open": 10.2, "volume": 1000.0}},
            {OLD_ASSET: {"up_limit": 12.0, "down_limit": 8.0}},
        )
        asyncio.run(handle.buy(OLD_ASSET, 100, price=10.2, order_time=start, timeout=0.001))
        paper.on_quote(dated)
        assert paper.cash == pytest.approx(98_980.0)
        assert len(handle.query_trades()) == 1

        store.ensure_run(RID, "p1", start_date=DAY, fill_timing="next_open", bar_interval="1d")
        store.save_shadow_state(RID, "p1", cash=100_000.0, positions=[])
        runtime = StrategyRuntime(
            runtime_id=RID,
            mode="paper",
            strategy_name="Demo",
            strategy_id="s1",
            portfolio_id="p1",
            source_backtest_portfolio_id="bt",
            account_kind=BrokerKind.SIMULATION.value,
            status="running",
            config={
                "fill_mode": "next_open",
                "commission": 0.0,
                "stamp_duty": 0.0,
                "transfer_fee": 0.0,
                "min_commission": 0.0,
                "slippage_pct": 0.0,
            },
            interval="1d",
            principal=100_000.0,
            broker=handle,
        )

        manager = StrategyTaskManager()
        monkeypatch.setattr(manager, "_runtime", lambda _: runtime)
        monkeypatch.setattr(manager, "_ensure_model", lambda *_: None)
        monkeypatch.setattr(manager, "_trading_day", lambda: DAY)
        clock.current = dt.datetime.combine(DAY, dt.time(15, 5))
        paper.set_clock(clock.current)
        manager.run_eod(RID)

        first_actual = store.latest_daily(RID, "actual")
        assert first_actual is not None
        assert first_actual["date"] == DAY.isoformat()
        assert first_actual["cash"] == pytest.approx(99_000.0)
        assert first_actual["market_value"] == pytest.approx(1_100.0)
        assert first_actual["nav"] == pytest.approx(100_100.0)
        assert first_actual["trades"][0]["price"] == pytest.approx(10.2)
        assert paper.cash == pytest.approx(98_980.0)
        assert len(store.list_next_open_intents(runtime_id=f"{RID}:shadow")) == 1
        assert recorded.call_count == 1

        if failure == "factors_not_ready":
            monkeypatch.setattr(paper, "factors_ready", lambda *_: False)
        elif failure == "asset_error":

            class _BrokenBroker:
                port = paper
                positions: dict[str, object] = {}

                @property
                def asset(self) -> object:
                    raise RuntimeError("broker asset unavailable")

            runtime.broker = _BrokenBroker()
        else:
            runtime.broker = None

        manager.run_eod(RID)
        restarted = StrategyTaskManager()
        monkeypatch.setattr(restarted, "_runtime", lambda _: runtime)
        monkeypatch.setattr(restarted, "_ensure_model", lambda *_: None)
        monkeypatch.setattr(restarted, "_trading_day", lambda: DAY)
        restarted.run_eod(RID)

        repeated_actual = store.latest_daily(RID, "actual")
        assert repeated_actual is not None
        assert repeated_actual["cash"] == pytest.approx(99_000.0)
        assert repeated_actual["nav"] == pytest.approx(100_100.0)
        assert repeated_actual["trades"][0]["price"] == pytest.approx(10.2)
        assert paper.cash == pytest.approx(98_980.0)
        assert recorded.call_count == 1

        monkeypatch.setattr(restarted, "_trading_day", lambda: NEXT)
        restarted.run_eod(RID)

        assert store.get_run(RID)["last_tracking_date"] == NEXT.isoformat()
        shadow_next = store.latest_daily(RID, "dry_run")
        assert shadow_next is not None and shadow_next["date"] == NEXT.isoformat()
        assert len(shadow_next["trades"]) == 1
        assert shadow_next["trades"][0]["price"] == pytest.approx(10.0)
        actual_after_next = store.latest_daily(RID, "actual")
        assert actual_after_next is not None and actual_after_next["date"] == DAY.isoformat()
        assert actual_after_next["cash"] == pytest.approx(99_000.0)
    finally:
        paper.close()
        db.close()


def test_direct_repeated_reconcile_close_is_idempotent_across_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_tasks, "msg_hub", Mock())
    store = TrackingStore(tmp_path / "close.db")
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    monkeypatch.setattr(
        strategy_tasks,
        "_close_bars",
        lambda day, assets: {OLD_ASSET: {"open": 10.0, "close": 11.0}},
    )
    recorded = Mock()
    monkeypatch.setattr(strategy_tasks, "_record_close_event", recorded)
    runtime = SimpleNamespace(runtime_id=RID, portfolio_id="p1", config={"fill_mode": "next_open"})
    base = dict(
        runtime_id=RID,
        portfolio_id="p1",
        day=DAY,
        nav=1000.0,
        cash=900.0,
        market_value=100.0,
        positions=[{"asset": OLD_ASSET, "shares": 10}],
        trades=[{"asset": OLD_ASSET, "price": 10.2, "shares": 10, "side": 1}],
    )
    store.save_daily(**base, source="actual")
    store.save_daily(**base, source="dry_run")

    StrategyTaskManager()._reconcile_close(runtime, DAY)
    store = TrackingStore(store.path)
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    StrategyTaskManager()._reconcile_close(runtime, DAY)

    for source in ("actual", "dry_run"):
        row = store.latest_daily(RID, source)
        assert row is not None
        assert row["cash"] == pytest.approx(902.0)
        assert row["market_value"] == pytest.approx(110.0)
        assert row["nav"] == pytest.approx(1012.0)
        assert row["trades"] == base["trades"]
    assert recorded.call_count == 1

    store.save_daily(**base, source="actual")
    StrategyTaskManager()._reconcile_close(runtime, DAY)
    refreshed = store.latest_daily(RID, "actual")
    assert refreshed is not None
    assert refreshed["cash"] == pytest.approx(902.0)
    assert refreshed["nav"] == pytest.approx(1012.0)


@pytest.mark.asyncio
async def test_missed_eod_settlement_paper_plans_t1_sell_matching_shadow_without_mutating_account(
    tmp_path, monkeypatch
):
    _isolate_calendar(monkeypatch)
    monkeypatch.setattr(strategy_tasks, "msg_hub", Mock())

    start = dt.datetime.combine(DAY, dt.time(9, 30))
    paper, handle, hub, store, clock = _paper_stack(
        tmp_path, monkeypatch, principal=100_000.0, start=start
    )
    try:
        dated = _seed_quotes(
            hub,
            paper,
            start,
            {
                OLD_ASSET: {"price": 20.0, "open": 20.0, "volume": 10_000.0},
                RESTING_ASSET: {"price": 10.0, "open": 10.0, "volume": 10_000.0},
                NEW_ASSET: {"price": 10.0, "open": 10.0, "volume": 10_000.0},
            },
            {
                OLD_ASSET: {"up_limit": 22.0, "down_limit": 18.0},
                RESTING_ASSET: {"up_limit": 11.0, "down_limit": 9.0},
                NEW_ASSET: {"up_limit": 11.0, "down_limit": 9.0},
            },
        )
        await handle.buy(OLD_ASSET, 4000, price=20.0, order_time=start, timeout=0.001)
        await handle.buy(RESTING_ASSET, 100, price=9.5, order_time=start, timeout=0.001)
        paper.on_quote(dated)
        assert handle.positions[OLD_ASSET].shares == 4000
        assert handle.positions[OLD_ASSET].avail == 0
        assert paper.cash == pytest.approx(20_000.0)
        assert len(paper._active_orders[RESTING_ASSET]) == 1

        with pytest.raises(InsufficientPosition):
            await handle.sell(OLD_ASSET, 4000, price=20.0, order_time=start, timeout=0.001)

        close_t = dt.datetime.combine(DAY, dt.time(17, 30))
        clock.current = close_t
        paper.set_clock(close_t)
        assert handle.positions[OLD_ASSET].avail == 0

        ranked = [
            {
                "asset": NEW_ASSET,
                "name": "Target",
                "rank": 1,
                "ml_score": 1.0,
                "kline_pattern": "",
                "signal_reason": "",
            }
        ]
        paper_strategy = LightGBM1DStrategy(handle, {"top_k": 1, "fill_mode": "next_open"})
        monkeypatch.setattr(
            paper_strategy,
            "_rank_for_bar",
            lambda _tm: (ranked, [], {NEW_ASSET: 1}),
        )

        mgr = StrategyRuntimeManager(tracking=store)
        runtime = StrategyRuntime(
            runtime_id=RID,
            mode="paper",
            strategy_name="LightGBM1DStrategy",
            strategy_id="s1",
            portfolio_id="p1",
            source_backtest_portfolio_id="bt",
            account_kind=BrokerKind.SIMULATION.value,
            status="running",
            config={"top_k": 1, "fill_mode": "next_open"},
            interval="1d",
            principal=100_000.0,
            broker=handle,
        )
        mgr._strategy_runtimes[RID] = runtime
        monkeypatch.setattr(mgr, "_next_open_decision_day", lambda _now: DAY)
        monkeypatch.setattr(
            "quantide.service.strategy_session.prepare_paper_universe",
            lambda *_args, **_kwargs: None,
        )
        session = StrategySession(
            mgr,
            runtime,
            paper_strategy,
            [],
            handle,
            "1d",
            "next_open",
            (NextOpenBrokerProxy, NextOpenBarBrokerProxy),
        )
        await session._daily_signal(close_t)

        shadow = ShadowBroker(
            portfolio_id="p1",
            principal=100_000.0,
            config={"fill_mode": "next_open"},
            trade_date=DAY,
            cash=20_000.0,
            positions=[
                {"asset": OLD_ASSET, "shares": 4000, "avail": 0, "price": 20.0, "mv": 80_000.0}
            ],
        )
        shadow._price_cache[OLD_ASSET] = 20.0
        shadow_proxy = NextOpenBrokerProxy(
            shadow,
            runtime_id=f"{RID}:shadow",
            portfolio_id="p1",
            strategy_id="s1:shadow",
            signal_date=DAY,
            store=store,
        )
        shadow_strategy = LightGBM1DStrategy(shadow_proxy, {"top_k": 1, "fill_mode": "next_open"})
        sold = await shadow_strategy._sell_non_targets(shadow_proxy.positions, {NEW_ASSET}, close_t)
        await shadow_strategy._buy_target_candidates(ranked, sold, close_t)

        paper_intents = store.list_next_open_intents(runtime_id=RID, target_date=NEXT)
        shadow_intents = store.list_next_open_intents(runtime_id=f"{RID}:shadow", target_date=NEXT)
        expected = [
            ("sell_percent", [OLD_ASSET, 1.0]),
            ("buy_amount", [NEW_ASSET, 19_600.0]),
        ]
        assert [(row["method"], row["args"]) for row in paper_intents] == expected
        assert [(row["method"], row["args"]) for row in shadow_intents] == expected

        assert paper._positions[OLD_ASSET].avail == 0
        assert handle.positions[OLD_ASSET].avail == 0
        assert paper.cash == pytest.approx(20_000.0)
        assert len(paper._active_orders[RESTING_ASSET]) == 1
        assert len(handle.query_trades()) == 1
        with pytest.raises(InsufficientPosition):
            await handle.sell(OLD_ASSET, 4000, price=20.0, order_time=close_t, timeout=0.001)

        open_t1 = dt.datetime.combine(NEXT, dt.time(9, 30))
        clock.current = open_t1
        paper.set_clock(open_t1)
        _seed_quotes(
            hub,
            paper,
            open_t1,
            {
                OLD_ASSET: {"price": 20.0, "open": 20.0, "volume": 10_000.0},
                NEW_ASSET: {"price": 10.0, "open": 10.0, "volume": 10_000.0},
            },
            {
                OLD_ASSET: {"up_limit": 22.0, "down_limit": 18.0},
                NEW_ASSET: {"up_limit": 11.0, "down_limit": 9.0},
            },
        )
        assert await mgr.process_next_open_intents(RID, open_t1) == 2
        assert OLD_ASSET not in handle.positions
        assert handle.positions[NEW_ASSET].shares > 0
        assert opening_print.get() is None
    finally:
        paper.close()
        db.close()


@pytest.mark.asyncio
async def test_t1_projection_respects_live_intraday_and_raw_paper_boundaries(tmp_path, monkeypatch):
    _isolate_calendar(monkeypatch)
    start = dt.datetime.combine(DAY, dt.time(9, 30))
    paper, handle, hub, store, _clock = _paper_stack(tmp_path, monkeypatch, start=start)
    try:
        dated = _seed_quotes(
            hub,
            paper,
            start,
            {OLD_ASSET: {"price": 20.0, "open": 20.0, "volume": 10_000.0}},
            {OLD_ASSET: {"up_limit": 22.0, "down_limit": 18.0}},
        )
        await handle.buy(OLD_ASSET, 4000, price=20.0, order_time=start, timeout=0.001)
        paper.on_quote(dated)

        live_handle = PortBackedBroker(
            port=paper,
            portfolio_id="gateway",
            kind=BrokerKind.QMT,
            portfolio_name="live-gateway",
            status=True,
            is_connected=True,
        )
        live_proxy = NextOpenBrokerProxy(
            live_handle,
            runtime_id="live:gateway:s1",
            portfolio_id="gateway",
            strategy_id="s1",
            signal_date=DAY,
            store=store,
        )
        assert live_proxy.positions[OLD_ASSET].avail == 0

        wrapped_live_proxy = NextOpenBrokerProxy(
            StrategyBrokerProxy(live_handle, "s1"),
            runtime_id="live:gateway:s1",
            portfolio_id="gateway",
            strategy_id="s1",
            signal_date=DAY,
            store=store,
        )
        assert wrapped_live_proxy.positions[OLD_ASSET].avail == 0

        paper_as_live_proxy = NextOpenBrokerProxy(
            handle,
            runtime_id="live:p1:s1",
            portfolio_id="p1",
            strategy_id="s1",
            signal_date=DAY,
            store=store,
        )
        assert paper_as_live_proxy.positions[OLD_ASSET].avail == 0

        intraday_proxy = NextOpenBarBrokerProxy(
            handle,
            runtime_id=RID,
            portfolio_id="p1",
            strategy_id="s1",
            signal_bar=dt.datetime.combine(DAY, dt.time(10, 0)),
            store=store,
        )
        assert intraday_proxy.positions[OLD_ASSET].avail == 0

        raw_paper_proxy = NextOpenBrokerProxy(
            paper,
            runtime_id=RID,
            portfolio_id="p1",
            strategy_id="s1",
            signal_date=DAY,
            store=store,
        )
        projected_list = raw_paper_proxy.positions
        assert isinstance(projected_list, list)
        assert projected_list[0].avail == 4000
        assert paper.positions[0].avail == 0

        shadow = ShadowBroker(
            portfolio_id="gateway",
            principal=100_000.0,
            config={"fill_mode": "next_open"},
            trade_date=DAY,
            cash=20_000.0,
            positions=[
                {"asset": OLD_ASSET, "shares": 4000, "avail": 0, "price": 20.0, "mv": 80_000.0}
            ],
        )
        shadow._price_cache[OLD_ASSET] = 20.0
        live_shadow_proxy = NextOpenBrokerProxy(
            shadow,
            runtime_id="live:gateway:s1:shadow",
            portfolio_id="gateway",
            strategy_id="s1:shadow",
            signal_date=DAY,
            store=store,
        )
        assert live_shadow_proxy.positions[OLD_ASSET].avail == 4000
        assert shadow.positions[OLD_ASSET].avail == 0
    finally:
        paper.close()
        db.close()
