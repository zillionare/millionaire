"""Offline auction contract: real publisher adapters, registry, queue, matcher and ledger."""

import asyncio
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import pytest

from quantide.core.enums import Topics
from quantide.core.errors import InsufficientPosition
from quantide.core.message import msg_hub
from quantide.core.runtime.adapter_registry import AdapterRegistry
from quantide.data.fetchers.tencent import TencentDataFetcher
from quantide.data.fetchers.tushare_realtime import TushareRealtimeFetcher
from quantide.data.sqlite import db
from quantide.providers.extensions import publish_quotes
from quantide.providers.tencent_publisher import TencentPublisher
from quantide.providers.tushare_publisher import TusharePublisher
from quantide.service.maintenance import snapshot_accounts
from quantide.service.market_data_hub import MarketDataHub
from quantide.service.registry import BrokerRegistry
from quantide.service.runtime_models import StrategyRuntime
from quantide.service.runtime_quotes import RuntimeQuotes
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_tracking import TrackingStore

S = "600519.SH"
OPEN = dt.datetime(2024, 1, 3, 9, 30)


@pytest.fixture
def account(tmp_path, monkeypatch, request):
    clock = NS(current=OPEN)
    monkeypatch.setattr("quantide.service.sim_broker.market_now", lambda: clock.current)
    hub = MarketDataHub()
    if getattr(request, "param", None) == "formal":
        from quantide.service.preopen import preopen

        hub.preopen = preopen
    db.init(tmp_path / "paper.db")
    store = TrackingStore(tmp_path / "track.db")
    mgr = StrategyRuntimeManager(store)
    reg = BrokerRegistry()
    monkeypatch.setattr(reg, "_brokers", {})
    monkeypatch.setattr(reg, "_default", None)
    mgr._runtime = NS(registry=reg, adapters=AdapterRegistry())
    cfg = {"pool": [S], "fill_mode": "next_open", "slippage": 0.0}
    pid, handle = mgr._create_paper_handle("demo", 100000, cfg, hub)
    rt = StrategyRuntime(
        "r",
        "paper",
        "demo",
        "s",
        pid,
        "sim",
        "running",
        cfg,
        symbols=mgr._extract_symbols(cfg),
        broker=handle,
    )
    mgr._strategy_runtimes["r"] = rt
    demand = RuntimeQuotes(mgr, rt, "1d")
    demand.refresh()

    def publish(topic, rows):
        if topic == Topics.STOCK_LIMIT.value:
            hub._on_limits(rows)
            handle.port.on_limit(rows)
        elif topic == Topics.QUOTES_ALL.value:
            hub._on_quotes(rows)
            handle.port.on_quote(rows)

    monkeypatch.setattr(msg_hub, "publish", publish)
    try:
        yield NS(h=handle, hub=hub, mgr=mgr, rt=rt, store=store, clock=clock, demand=demand)
    finally:
        demand.close()
        handle.port.close()
        db.close()


def enqueue(a, amount=10000):
    return a.store.enqueue_next_open_intent(
        runtime_id="r",
        strategy_id="s",
        portfolio_id=a.rt.portfolio_id,
        signal_date=dt.date(2024, 1, 2),
        target_date=OPEN.date(),
        method="buy_amount",
        args=[S, amount],
        kwargs={},
        intent_key=str(amount),
    )


def push(source, hub, stamp, monkeypatch):
    calendar = NS(is_trade_day=lambda _: True)
    if source == "tushare":
        client = Mock()
        client.stk_limit.return_value = pd.DataFrame(
            [dict(ts_code=S, trade_date="20240103", up_limit=11, down_limit=9)]
        )
        client.rt_k.return_value = pd.DataFrame(
            [
                dict(
                    ts_code=S,
                    open=10,
                    low=10,
                    high=10.5,
                    close=10.5,
                    pre_close=9.9,
                    vol=2000,
                    amount=20000,
                    trade_time=stamp.strftime("%Y%m%d%H%M%S"),
                )
            ]
        )
        pub = TusharePublisher(TushareRealtimeFetcher(client), hub, calendar, lambda: stamp)
        monkeypatch.setattr("quantide.providers.tushare_publisher.scheduler.add_job", Mock())
        pub.start()
        try:
            assert pub.publish_once() == 1
        finally:
            pub.stop()
        assert "trade_time" in client.rt_k.call_args.kwargs["fields"]
        assert client.rt_k.call_args.kwargs["ts_code"] == S
    elif source == "wire":
        from quantide.data.models.calendar import calendar as trading_days
        from quantide.providers import quote_plan, quote_transport, workshop
        from tests.unit.quantide.service.test_source_harness import PLAN

        feed = quote_plan.Feed(PLAN, PLAN["endpoint"])
        raw = f'row_sh600519="{stamp:%Y%m%d%H%M%S}|10.5|10|9.9|10.5|10|20|0/20000|11|9";'
        monkeypatch.setattr(quote_transport, "_get", lambda *_: raw.encode())
        monkeypatch.setattr(workshop, "market_now", lambda: stamp)
        monkeypatch.setattr(trading_days, "is_trade_day", lambda _: True)
        monkeypatch.setattr(workshop.scheduler, "add_job", Mock())
        pub = workshop.WorkshopPublisher(
            feed.fetch, feed.normalize, publish_quotes, hub.subscribed_symbols
        )
        pub.start()
        try:
            pub.poll()
            assert feed.take_payload() is None
        finally:
            pub.stop()
    elif source == "tencent":
        fields = [""] * 49
        for i, v in {
            3: 10.5,
            4: 9.9,
            5: 10,
            6: 20,
            30: stamp.strftime("%Y%m%d%H%M%S"),
            33: 10.5,
            34: 10,
            37: 2,
            47: 11,
            48: 9,
        }.items():
            fields[i] = str(v)
        asset, quote = TencentDataFetcher._parse_quote_line(
            'v_sh600519="' + "~".join(fields) + '";'
        )
        fetch = Mock()
        fetch.fetch_quote_snapshot.return_value = {asset: quote}
        pub = TencentPublisher([S], fetcher=fetch, calendar=calendar, access_check=lambda: None)
        assert pub._tick(stamp) == 1
    else:
        publish_quotes(
            {S: dict(price=10.5, open=10, volume=20, amount=20, ts=stamp)},
            {S: dict(up_limit=11, down_limit=9)},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["tushare", "tencent", "extension", "wire"])
@pytest.mark.parametrize("delay", [0, 360])
async def test_first_confirmed_frame_can_fill_once(account, source, delay, monkeypatch):
    a = account
    assert a.hub.subscribed_symbols() == [S]
    row = enqueue(a)
    if delay:
        assert await a.mgr.process_next_open_intents("r", OPEN) == 0
        assert a.store.list_next_open_intents() and not a.h.orders
    stamp = OPEN + dt.timedelta(seconds=delay)
    a.clock.current = stamp
    push(source, a.hub, stamp, monkeypatch)
    snapshot = a.hub.snapshot([S])[S]
    assert (snapshot.price, snapshot.open, snapshot.volume, snapshot.amount) == (10.5, 10, 20, 20)
    assert await a.mgr.process_next_open_intents("r", stamp.replace(hour=1, tzinfo=dt.UTC)) == 1
    assert await a.mgr.process_next_open_intents("r", stamp) == 0
    assert len(a.h.orders) == len(a.h.query_trades()) == 1
    trade = a.h.query_trades()[0]
    assert (trade.qtoid, trade.price, trade.tm, trade.shares) == (row["intent_id"], 10, stamp, 900)
    a.store.mark_next_open_intent(row["intent_id"], status="processing")
    assert await a.mgr.process_next_open_intents("r", stamp) == 0
    assert len(a.store.list_next_open_intents(status="processed")) == 1
    assert len(a.h.query_trades()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["tushare", "tencent", "extension", "wire"])
@pytest.mark.parametrize("account", ["formal"], indirect=True)
async def test_registered_auction_waits_for_dated_factor(account, source, monkeypatch, tmp_path):
    from quantide.data.opening_factors import opening_factors

    monkeypatch.setattr(opening_factors, "_root", tmp_path / "factors")
    monkeypatch.setattr(opening_factors, "_cache", {})
    a = account
    enqueue(a)
    push(source, a.hub, OPEN, monkeypatch)
    assert await a.mgr.process_next_open_intents("r", OPEN) == 0
    assert not a.h.orders and not a.h.query_trades()
    opening_factors.publish(
        OPEN.date(), pd.DataFrame([dict(asset=S, date=OPEN.date(), adjust=4.0)])
    )
    assert await a.mgr.process_next_open_intents("r", OPEN) == 1
    assert await a.mgr.process_next_open_intents("r", OPEN) == 0
    (trade,) = a.h.query_trades()
    assert (trade.price, trade.tm, trade.shares) == (10, OPEN, 900)


@pytest.mark.asyncio
async def test_auction_rejects_bad_evidence_and_expires_without_an_order(account):
    a = account
    enqueue(a)
    for patch in [
        dict(ts=None),
        dict(ts=OPEN - dt.timedelta(seconds=1)),
        dict(ts=OPEN - dt.timedelta(days=1)),
        dict(ts=OPEN + dt.timedelta(seconds=1)),
        dict(open=0),
        dict(open=float("nan")),
        dict(volume=0),
    ]:
        a.hub._on_quotes({S: {"price": 10, "open": 10, "ts": OPEN, "volume": 20, **patch}})
        assert await a.mgr.process_next_open_intents("r", OPEN) == 0
        assert len(a.store.list_next_open_intents()) == 1
    assert await a.mgr.process_next_open_intents("r", OPEN + dt.timedelta(days=1)) == 0
    assert a.store.list_next_open_intents(status="failed") and not a.h.orders


@pytest.mark.asyncio
async def test_account_reservations_survive_partial_cancel_reload_and_expiry(account):
    a = account
    enqueue(a)
    publish_quotes({S: dict(price=10, open=10, ts=OPEN, volume=2)}, {S: dict(up=11, down=9)})
    await a.mgr.process_next_open_intents("r", OPEN)
    assert a.h.positions[S].shares == 200
    await asyncio.to_thread(snapshot_accounts)
    assert not a.h.port._active_orders
    assert a.h.positions[S].avail == 200
    a.clock.current += dt.timedelta(days=1)
    order = await a.h.sell(S, 200, price=10, timeout=0.001)
    frame = {S: dict(price=10, ts=a.clock.current, volume=1)}
    a.h.port.on_quote(frame)
    a.h.port.close()
    loaded = PaperBroker.load(a.rt.portfolio_id, market_data=a.hub)
    try:
        loaded.on_quote(frame)
        assert loaded.positions[0].shares == 100
        with pytest.raises(InsufficientPosition):
            await loaded.sell(S, 100, timeout=0.001)
        await loaded.cancel_order(order.qt_oid)
        await loaded.sell(S, 100, timeout=0.001)
        loaded.on_quote(frame)
        assert loaded.positions[0].shares == 100
        a.clock.current += dt.timedelta(days=1)
        loaded.on_quote({S: dict(price=10, ts=a.clock.current, volume=3)})
        assert not loaded._active_orders
        assert len(loaded.query_trades()) == 2
    finally:
        loaded.close()


@pytest.mark.asyncio
async def test_session_retries_cold_cron_and_ignores_unrelated_order(account, monkeypatch):
    from quantide.service.discovery import strategy_loader
    from quantide.strategies.example.dual_ma import DualMAStrategy

    a = account
    a.rt.strategy_name = "DualMAStrategy"
    a.rt.config = {"symbol": S, "fill_mode": "next_open", "slippage": 0.0}
    monkeypatch.setattr(
        strategy_loader, "load_from_cache", lambda: {"DualMAStrategy": DualMAStrategy}
    )
    session = a.mgr._prepare_session(a.rt, "1d")
    await session.start()
    try:
        a.demand.close()
        assert a.hub.subscribed_symbols() == [S]
        enqueue(a)
        assert await a.mgr.process_next_open_intents("r", OPEN) == 0
        push("extension", a.hub, OPEN, monkeypatch)
        unrelated = await a.h.buy(S, 100, price=10, timeout=0.001)
        await session.tick(OPEN)
        assert len(a.h.query_trades()) == 1
        assert not a.h.query_trades(unrelated.qt_oid)
        await session.tick(OPEN)
        assert len(a.h.query_trades()) == 1
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_no_order_id_does_not_count_as_acceptance(account, monkeypatch):
    a = account
    enqueue(a, amount=1)
    push("extension", a.hub, OPEN, monkeypatch)
    assert await a.mgr.process_next_open_intents("r", OPEN) == 0
    assert not a.h.orders and not a.store.list_next_open_intents(status="processed")
    assert a.store.list_next_open_intents(status="failed")[0]["error"]


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "Asia/Tokyo", "UTC"])
def test_first_slot_uses_exchange_print_not_poll_time(account, monkeypatch, zone):
    from zoneinfo import ZoneInfo

    import quantide.service.minute_bar_aggregator as module

    a = account
    a.demand.close()
    clock = OPEN.replace(hour=10, minute=1, tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(
        ZoneInfo(zone)
    )

    def ceiling(moment, frame):
        assert moment == OPEN.replace(minute=40)
        return moment.replace(hour=10, minute=0)

    calendar = NS(is_trade_day=lambda _: True, ceiling=ceiling)
    agg = module.MinuteBarAggregator(a.hub, clock=lambda: clock, calendar=calendar)
    monkeypatch.setattr(module, "minute_bar_aggregator", agg)
    monkeypatch.setattr(agg, "ensure_started", lambda: None)
    demand = RuntimeQuotes(a.mgr, a.rt, "30m")
    other = RuntimeQuotes(a.mgr, a.rt, "30m")
    demand.refresh()
    other.refresh()
    demand.close()
    assert a.hub.subscribed_symbols() == [S]
    a.hub._on_quotes(
        {S: dict(price=10, ts=OPEN.replace(hour=1, minute=40, tzinfo=dt.UTC), volume=1)}
    )
    agg.sample_once()
    assert [r["date"] for r in agg.completed(S)] == [OPEN.replace(hour=10, minute=0)]
    assert agg.forming(S) is None
    other.close()
    assert not a.hub.subscribed_symbols()


@pytest.mark.asyncio
async def test_out_of_order_volume_and_replayed_frame_do_not_spend_twice(account):
    a = account
    await a.h.buy(S, 300, price=10, timeout=0.001)
    for seconds, volume in [(1, 1), (0, 3), (1, 1), (2, 1)]:
        a.h.port.on_quote(
            {S: dict(price=10, volume=volume, ts=OPEN + dt.timedelta(seconds=seconds))}
        )
    assert a.h.positions[S].shares == 100
    a.h.port.on_quote({S: dict(price=10, volume=2, ts=OPEN + dt.timedelta(seconds=3))})
    assert a.h.positions[S].shares == 200


@pytest.mark.asyncio
async def test_stale_30m_cross_cannot_be_filed_as_new(account, monkeypatch):
    import polars as pl

    from quantide.strategies.templates.rule_30m import Rule30mStrategy

    strategy = Rule30mStrategy(account.h, dict(symbols=[S], fast=2, slow=3, volume_ratio=0))
    end = OPEN.replace(hour=10, minute=0)
    yesterday = end - dt.timedelta(days=1)
    bars = pl.DataFrame(
        dict(
            date=[yesterday - dt.timedelta(minutes=30 * i) for i in reversed(range(4))],
            close=[4, 2, 2, 5],
            volume=[10] * 4,
        )
    )
    monkeypatch.setattr(strategy, "get_bars", lambda *args, **kwargs: bars)
    await strategy.on_bar(end)
    assert strategy._data_missing and strategy.completed_bars == 0 and not account.h.orders


def test_paper_deployment_distinguishes_source_demand_and_wait(account):
    from quantide.web.pages.strategy_deployment import _paper_feed_notice

    runtime = NS(market_data=account.hub, adapters=AdapterRegistry())
    req = NS(app=NS(state=NS(runtime=runtime)))
    assert "未检测到" in _paper_feed_notice(req, account.rt)
    runtime.adapters.register("quote_publisher", "extension", object())
    assert "等待当日" in _paper_feed_notice(req, account.rt)
    account.demand.close()
    assert "尚未覆盖" in _paper_feed_notice(req, account.rt)
