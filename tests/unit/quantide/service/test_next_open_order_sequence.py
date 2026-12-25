"""Regressions for next-open intent ordering and positional order_time stamping."""

from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import OrderSide
from quantide.service import shadow_broker
from quantide.service.runtime_proxies import NextOpenBrokerProxy
from quantide.service.shadow_broker import ShadowBroker
from quantide.service.shadow_daily import DailyReplay, process_open_orders, save_open_state
from quantide.service.strategy_tracking import TrackingStore

SIGNAL_DAY = dt.date(2026, 12, 25)
TARGET_DAY = dt.date(2026, 12, 28)
SIGNAL_TIME = dt.datetime(2026, 12, 25, 15, 0, 0)
OPEN_TIME = dt.datetime(2026, 12, 28, 9, 30, 0)


def _make_proxy(store: TrackingStore, runtime_id: str) -> NextOpenBrokerProxy:
    return NextOpenBrokerProxy(
        object(),
        runtime_id=runtime_id,
        portfolio_id="p1",
        strategy_id=runtime_id,
        signal_date=SIGNAL_DAY,
        store=store,
    )


def _mock_daily_bars(monkeypatch: pytest.MonkeyPatch, assets: tuple[str, ...]) -> None:
    def _bars(start: dt.date, end: dt.date, **kwargs: Any) -> pl.DataFrame:
        if start != TARGET_DAY:
            return pl.DataFrame()
        requested = kwargs.get("assets")
        chosen = list(assets) if requested is None else [a for a in assets if a in requested]
        if not chosen:
            return pl.DataFrame()
        return pl.DataFrame(
            [
                {
                    "asset": asset,
                    "date": start,
                    "open": 20.0,
                    "close": 21.0,
                    "volume": 1000.0,
                    "up_limit": 22.0,
                    "down_limit": 18.0,
                }
                for asset in chosen
            ]
        )

    monkeypatch.setattr(shadow_broker.daily_bars, "get_bars_in_range", _bars)


def _make_shadow_broker(
    *,
    cash: float,
    positions: list[dict[str, Any]],
    preload_assets: tuple[str, ...] = (),
) -> ShadowBroker:
    broker = ShadowBroker(
        portfolio_id="p1",
        principal=100000.0,
        config={"fill_mode": "next_open", "slippage": 0},
        trade_date=TARGET_DAY,
        cash=cash,
        positions=positions,
        bar_time=OPEN_TIME,
    )
    for asset in preload_assets:
        broker._open_cache[asset] = 20.0
        broker._price_cache[asset] = 21.0
        broker._limit_cache[asset] = (18.0, 22.0)
    broker.settle_t1()
    return broker


@pytest.mark.parametrize("minute", [False, True])
def test_same_second_retry_and_reopen_preserve_order(tmp_path, minute):
    store = TrackingStore(tmp_path / "orders.db")
    rid = "r:shadow"
    slot = OPEN_TIME if minute else None

    def enqueue(asset):
        return store.enqueue_next_open_intent(
            runtime_id=rid,
            portfolio_id="p",
            strategy_id="s",
            signal_date=SIGNAL_DAY,
            target_date=TARGET_DAY,
            target_bar=slot,
            method="buy",
            args=[asset, 100],
            kwargs={},
            intent_key=asset,
        )

    assets = ["600003.SH", "600001.SH", "600002.SH"]
    ids = [enqueue(asset)["intent_id"] for asset in assets]
    # Exercise the tie-break explicitly, regardless of wall clock speed.
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE strategy_next_open_intents SET created_at=?", (SIGNAL_TIME.isoformat(),))
    for asset in reversed(assets):
        enqueue(asset)
    assert store.claim_next_open_intent(ids[0])["status"] == "processing"
    store.mark_next_open_intent(ids[0], status="pending")
    reopened = TrackingStore(store.path)
    pending = reopened.list_next_open_intents(runtime_id=rid, target_bar=slot)
    assert [r["intent_id"] for r in pending] == ids
    for intent_id in reversed(ids):
        reopened.mark_next_open_intent(intent_id, status="processed")
    processed = reopened.processed_shadow_orders("r", TARGET_DAY)
    assert [r["intent_id"] for r in processed] == ([] if minute else ids)


def test_existing_legacy_sqlite_table_uses_insertion_order_and_survives_restart(
    tmp_path: Any,
) -> None:
    path = tmp_path / "legacy-intents.db"
    created = SIGNAL_TIME.isoformat(timespec="seconds")
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE strategy_next_open_intents (
                intent_id TEXT PRIMARY KEY,
                intent_key TEXT NOT NULL,
                runtime_id TEXT NOT NULL,
                portfolio_id TEXT NOT NULL,
                strategy_id TEXT NOT NULL DEFAULT '',
                signal_date TEXT NOT NULL,
                target_date TEXT NOT NULL,
                method TEXT NOT NULL,
                args TEXT NOT NULL DEFAULT '[]',
                kwargs TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                processed_at TEXT NOT NULL DEFAULT '',
                UNIQUE(runtime_id, intent_key)
            );
            """
        )
        pending_rows = [
            ("fff-1", "k1", "r", "pending", ""),
            ("888-2", "k2", "r", "pending", ""),
            ("000-3", "k3", "r", "pending", ""),
        ]
        processed_rows = [
            ("zzz-1", "s1", "r:shadow", "processed", "2026-12-28T09:30:00"),
            ("aaa-2", "s2", "r:shadow", "processed", "2026-12-28T09:30:00"),
        ]
        for intent_id, key, rid, status, processed_at in pending_rows + processed_rows:
            connection.execute(
                """
                INSERT INTO strategy_next_open_intents
                (intent_id, intent_key, runtime_id, portfolio_id, strategy_id,
                 signal_date, target_date, method, args, kwargs,
                 status, error, created_at, processed_at)
                VALUES (?, ?, ?, 'p', 's', ?, ?, 'buy', '["000001.SZ", 100]', '{}',
                        ?, '', ?, ?)
                """,
                (
                    intent_id,
                    key,
                    rid,
                    SIGNAL_DAY.isoformat(),
                    TARGET_DAY.isoformat(),
                    status,
                    created,
                    processed_at,
                ),
            )

    for reader in (TrackingStore(path), TrackingStore(path)):
        pending = reader.list_next_open_intents(runtime_id="r", target_date=TARGET_DAY)
        processed = reader.processed_shadow_orders("r", TARGET_DAY)
        assert [row["intent_id"] for row in pending] == ["fff-1", "888-2", "000-3"]
        assert [row["intent_id"] for row in processed] == ["zzz-1", "aaa-2"]


def test_process_open_orders_uses_stamp_submit_time_for_positional_order_time(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "quantide.service.runtime_proxies.calendar.day_shift", lambda _day, _n: TARGET_DAY
    )
    store = TrackingStore(tmp_path / "process-open.db")
    rid = "r:shadow"
    sell_asset, buy_asset = "600001.SH", "000001.SZ"

    proxy = _make_proxy(store, rid)
    asyncio.run(proxy.sell(sell_asset, 4000, 0, SIGNAL_TIME))
    asyncio.run(proxy.buy_amount(buy_asset, 60000.0, 0, SIGNAL_TIME))

    rows = store.list_next_open_intents(runtime_id=rid, target_date=TARGET_DAY)
    assert rows[0]["args"] == [sell_asset, 4000, 0, None]

    broker = _make_shadow_broker(
        cash=20000.0,
        positions=[{"asset": sell_asset, "shares": 4000, "avail": 0, "price": 20.0, "mv": 80000.0}],
        preload_assets=(sell_asset, buy_asset),
    )
    with store.transaction() as tx:
        processed = process_open_orders(rows, broker, OPEN_TIME, tx)

    assert processed == 2
    assert store.list_next_open_intents(runtime_id=rid, status="failed") == []
    assert [(trade["side"], trade["asset"], trade["tm"]) for trade in broker.trades] == [
        (OrderSide.SELL.value, sell_asset, OPEN_TIME.isoformat(timespec="seconds")),
        (OrderSide.BUY.value, buy_asset, OPEN_TIME.isoformat(timespec="seconds")),
    ]
    assert sell_asset not in broker.positions
    assert buy_asset in broker.positions


def test_pending_and_processed_shadow_orders_replay_identically_same_day(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "quantide.service.runtime_proxies.calendar.day_shift", lambda _day, _n: TARGET_DAY
    )
    sell_asset, buy_asset = "600001.SH", "000001.SZ"
    _mock_daily_bars(monkeypatch, (sell_asset, buy_asset))

    pre_state = {
        "cash": 20000.0,
        "positions": [
            {"asset": sell_asset, "shares": 4000, "avail": 0, "price": 20.0, "mv": 80000.0}
        ],
    }
    runtime = SimpleNamespace(runtime_id="r", portfolio_id="p1")

    async def _seed_store(db_name: str) -> TrackingStore:
        store = TrackingStore(tmp_path / db_name)
        store.ensure_run("r", "p1", start_date=SIGNAL_DAY)
        store.save_shadow_state("r", "p1", cash=pre_state["cash"], positions=pre_state["positions"])
        proxy = _make_proxy(store, "r:shadow")
        await proxy.sell(sell_asset, 4000, 0, SIGNAL_TIME)
        await proxy.buy_amount(buy_asset, 60000.0, 0, SIGNAL_TIME)
        return store

    store1 = asyncio.run(_seed_store("morning_replay.db"))
    store2 = asyncio.run(_seed_store("pending_replay.db"))

    morning_rows = store1.list_next_open_intents(runtime_id="r:shadow", target_date=TARGET_DAY)
    morning_broker = _make_shadow_broker(
        cash=pre_state["cash"],
        positions=pre_state["positions"],
        preload_assets=(sell_asset, buy_asset),
    )
    with store1.transaction() as tx:
        tx.save_open_basis("r", TARGET_DAY, pre_state)
        assert process_open_orders(morning_rows, morning_broker, OPEN_TIME, tx) == 2
        save_open_state("r", runtime, pre_state, morning_broker, OPEN_TIME, tx)

    reopened1 = TrackingStore(store1.path)
    processed_rows = reopened1.processed_shadow_orders("r", TARGET_DAY)
    assert [(row["method"], row["args"][0]) for row in processed_rows] == [
        ("sell", sell_asset),
        ("buy_amount", buy_asset),
    ]

    replay1 = DailyReplay(runtime, TARGET_DAY, reopened1)
    basis1 = replay1.opening_state()
    assert basis1 is not None
    replay_broker1 = _make_shadow_broker(
        cash=float(basis1["cash"]), positions=list(basis1["positions"])
    )
    assert replay1.execute_open(replay_broker1) is True

    replay2 = DailyReplay(runtime, TARGET_DAY, store2)
    basis2 = replay2.opening_state()
    assert basis2 is not None
    replay_broker2 = _make_shadow_broker(
        cash=float(basis2["cash"]), positions=list(basis2["positions"])
    )
    assert replay2.execute_open(replay_broker2) is True

    def _trade_signature(broker: ShadowBroker) -> list[tuple[str, int, int, float, str]]:
        return [(t["asset"], t["side"], t["shares"], t["price"], t["tm"]) for t in broker.trades]

    expected = _trade_signature(morning_broker)
    assert [item[0] for item in expected] == [sell_asset, buy_asset]
    assert [item[1] for item in expected] == [OrderSide.SELL.value, OrderSide.BUY.value]
    assert [item[4] for item in expected] == [OPEN_TIME.isoformat(timespec="seconds")] * 2
    assert _trade_signature(replay_broker1) == expected
    assert _trade_signature(replay_broker2) == expected
    assert replay_broker1.cash == pytest.approx(morning_broker.cash)
    assert replay_broker2.cash == pytest.approx(morning_broker.cash)
    assert set(morning_broker.positions) == {buy_asset}
    assert set(replay_broker1.positions) == {buy_asset}
    assert set(replay_broker2.positions) == {buy_asset}
