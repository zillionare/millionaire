"""Drive paper and shadow through identical dated openings without a live feed."""

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from quantide.data.sqlite import db
from quantide.service import strategy_tasks as tasks
from quantide.service.discovery import strategy_loader
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_tracking import TrackingStore
from tests.unit.quantide.service.test_daily_close_recovery import (
    DAY,
    NEW_ASSET,
    NEXT,
    OLD_ASSET,
    RID,
    _isolate_calendar,
    _paper_stack,
    _seed_quotes,
)


def _queue(store, signal, target, orders):
    for suffix in ("", ":shadow"):
        for index, (method, asset, amount) in enumerate(orders):
            store.enqueue_next_open_intent(
                runtime_id=RID + suffix,
                portfolio_id="p1",
                strategy_id="s1" + suffix,
                signal_date=signal,
                target_date=target,
                method=method,
                args=[asset, amount],
                kwargs={"price": 0},
                intent_key=f"{target}/{index}",
            )


@pytest.mark.parametrize("delay", [None, NEW_ASSET, OLD_ASSET])
def test_partial_quotes_restart_and_next_session(tmp_path, monkeypatch, delay):
    _isolate_calendar(monkeypatch)
    start = dt.datetime.combine(DAY, dt.time(9, 25))
    paper, handle, hub, store, clock = _paper_stack(tmp_path, monkeypatch, start=start)
    from quantide.data.opening_factors import opening_factors

    paper._strict_factors = True
    monkeypatch.setattr(opening_factors, "read", lambda day: {OLD_ASSET: 1.0, NEW_ASSET: 1.0})
    runtime = SimpleNamespace(
        runtime_id=RID,
        strategy_name="Demo",
        broker=handle,
        mode="paper",
        status="running",
        interval="1d",
        strategy_id="s1",
        portfolio_id="p1",
        principal=100000,
        config=dict(
            fill_mode="next_open",
            commission=0,
            stamp_duty=0,
            transfer_fee=0,
            min_commission=0,
            slippage_pct=0,
        ),
    )
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"Demo": object})

    def drain(stamp, symbols):
        reopened = TrackingStore(store.path)
        monkeypatch.setattr(tasks, "tracking_store", reopened)
        manager = StrategyRuntimeManager(tracking=reopened)
        manager._strategy_runtimes[RID] = runtime
        shadow = tasks.StrategyTaskManager()
        monkeypatch.setattr(shadow, "_runtime", lambda _: runtime)
        clock.current = stamp
        paper.set_clock(stamp)
        _seed_quotes(
            hub,
            paper,
            stamp,
            {a: dict(price=10.0, open=10.0, volume=100000.0) for a in symbols},
            {a: dict(up_limit=11.0, down_limit=9.0) for a in symbols},
        )
        actual = asyncio.run(manager.process_next_open_intents(RID, stamp))
        replayed = shadow.run_shadow_next_open(RID, stamp)
        assert actual == replayed
        state = reopened.get_shadow_state(RID)
        assert state["cash"] == pytest.approx(paper.cash)
        assert {p["asset"]: (p["shares"], p["avail"]) for p in state["positions"]} == {
            a: (p.shares, p.avail) for a, p in handle.positions.items()
        }
        return actual

    try:
        store.ensure_run(RID, "p1", start_date=DAY, fill_timing="next_open", bar_interval="1d")
        store.save_shadow_state(RID, "p1", cash=100000, positions=[])
        symbols = (OLD_ASSET, NEW_ASSET)
        _queue(store, DAY - dt.timedelta(days=1), DAY, [("buy", a, 100) for a in symbols])
        assert drain(start, []) == 0
        expected = symbols.index(delay) if delay else 2
        assert drain(start.replace(minute=30), [a for a in symbols if a != delay]) == expected
        assert drain(start.replace(minute=31), symbols) == 2 - expected
        assert drain(start.replace(minute=32), symbols) == 0
        assert len(store.open_snapshot(RID, DAY)["trades"]) == 2
        assert all(p.avail == 0 for p in handle.positions.values())
        store.update_run(RID, last_tracking_date=DAY.isoformat())
        _queue(store, DAY, NEXT, [("sell_percent", a, 1.0) for a in symbols])
        opening = dt.datetime.combine(NEXT, dt.time(9, 30))
        # A missing leading quote cannot consume another symbol's proceeds.
        # On the last retry, release executable orders despite a prolonged gap.
        assert drain(opening, [NEW_ASSET]) == 0
        assert drain(opening.replace(minute=34), [NEW_ASSET]) == 1
        assert drain(opening.replace(minute=35), symbols) == 1
        assert drain(opening.replace(minute=36), symbols) == 0
        assert not handle.positions
        assert paper.cash == pytest.approx(100000)
    finally:
        paper.close()
        db.close()


def test_preopen_only_evidence_retries_only_unconfirmed(monkeypatch):
    import threading

    from quantide.service import quote_observation as obs
    from tests.unit.quantide.service.test_quote_workshop import _sample, _time

    now = _time(9, 25)
    early = now - dt.timedelta(seconds=2)
    state = dict(
        symbols=[OLD_ASSET, NEW_ASSET],
        day=now.date().isoformat(),
        assets={},
        status="OBSERVING",
        misses=0,
    )
    requested = []

    def batch(symbols):
        requested.append(list(symbols))
        return [
            dict(
                _sample(now, asset),
                ts=(early if asset == OLD_ASSET and len(requested) == 1 else now).isoformat(),
            )
            for asset in symbols
        ]

    feed = SimpleNamespace(plan={"source": "wire"}, batch=batch)
    monkeypatch.setattr(obs, "market_now", lambda: now)
    obs._sample(state, feed, threading.Event(), None, now)
    assert state["assets"][OLD_ASSET]["preopen_frames"] == 1
    delay = obs._delay(state, feed, now)
    assert 0 < delay < 60
    now += dt.timedelta(seconds=delay)
    obs._sample(state, feed, threading.Event(), None, now)
    assert requested == [[OLD_ASSET, NEW_ASSET], [OLD_ASSET]]
    assert state["assets"][OLD_ASSET]["auction"]
    assert obs._delay(state, feed, now) == 60 - now.second


def test_quote_refresh_cannot_overwrite_racing_fill(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from quantide.service import tracking_quotes

    store = TrackingStore(tmp_path / "state.db")
    other = TrackingStore(store.path)
    store.save_shadow_state(
        RID, "p1", cash=1000, positions=[dict(asset=OLD_ASSET, shares=100, mv=1000)]
    )
    entered, writing, release = threading.Event(), threading.Event(), threading.Event()
    original = tracking_quotes._update_positions

    def pause(positions, quotes):
        entered.set()
        assert release.wait(4)
        return original(positions, quotes)

    monkeypatch.setattr(tracking_quotes, "_update_positions", pause)

    def fill():
        writing.set()
        other.save_shadow_state(RID, "p1", cash=2100, positions=[])

    with ThreadPoolExecutor(max_workers=2) as pool:
        marking = pool.submit(store.update_shadow_quotes, RID, {OLD_ASSET: {"price": 11}})
        assert entered.wait(3)
        order = pool.submit(fill)
        assert writing.wait(3)
        release.set()
        marking.result(timeout=4)
        order.result(timeout=4)
    state = store.get_shadow_state(RID)
    assert state["cash"] == 2100 and not state["positions"]


def test_suspension_keeps_valuation_but_unexplained_holes_stop_replay(tmp_path, monkeypatch):
    import polars as pl

    from quantide.service.shadow_broker import ShadowBroker
    from quantide.service.shadow_daily import DailyReplay
    from quantide.service.strategy_close_reconciliation import canonicalize_row

    monkeypatch.setattr("quantide.config.settings.get_data_home", lambda: str(tmp_path))
    data = tmp_path / "data"
    data.mkdir()
    store = TrackingStore(tmp_path / "tracking.db")
    runtime = SimpleNamespace(runtime_id=RID, portfolio_id="p1")
    store.ensure_run(RID, "p1", start_date=DAY)
    positions = [dict(asset=OLD_ASSET, shares=100, mv=1100, avail=100, price=10)]
    broker = ShadowBroker(
        portfolio_id="p1",
        trade_date=DAY,
        cash=2000,
        positions=positions,
        principal=3000,
        config={"fill_mode": "next_open"},
    )
    broker._price_cache[OLD_ASSET] = 0
    monkeypatch.setattr(broker, "has_daily_bar", lambda: True)
    _queue(store, DAY - dt.timedelta(days=1), DAY, [("sell", OLD_ASSET, 100)])
    assert not DailyReplay(runtime, DAY, store).execute_open(broker)
    pl.DataFrame({"asset": [OLD_ASSET], "date": [DAY]}).write_parquet(data / "suspensions.parquet")
    replay = DailyReplay(runtime, DAY, store)
    assert replay.execute_open(broker)
    assert replay.commit(broker, "") is not None
    assert not broker.trades
    assert store.get_run(RID)["last_tracking_date"] == DAY.isoformat()
    assert store.list_next_open_intents(runtime_id=RID + ":shadow", status="failed")
    corrected, _, _ = canonicalize_row(
        dict(positions=positions, cash=2000), {NEW_ASSET: {"close": 20}}
    )
    assert corrected["nav"] == 3100
