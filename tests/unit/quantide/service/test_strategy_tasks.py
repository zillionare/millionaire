"""per-strategy dry-run 任务注册/卸载测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from quantide.service.strategy_tasks import StrategyTaskManager
from quantide.service.strategy_tracking import TrackingStore


class _Broker:
    cash = 100000.0
    positions = {}


def test_attach_and_detach_registers_two_jobs(tmp_path, monkeypatch):
    import quantide.service.strategy_tasks as module

    store = TrackingStore(tmp_path / "track.db")
    monkeypatch.setattr(module, "tracking_store", store)
    fake_scheduler = MagicMock()
    monkeypatch.setattr(module.scheduler, "_scheduler", fake_scheduler)
    added = []
    monkeypatch.setattr(module.scheduler, "add_job", lambda *args, **kwargs: added.append(kwargs))
    manager = StrategyTaskManager()
    runtime = SimpleNamespace(
        runtime_id="paper:p1:Demo-1",
        portfolio_id="p1",
        mode="paper",
        status="running",
        config={"fill_timing": "auction_close"},
        principal=100000.0,
        broker=_Broker(),
        source_backtest_portfolio_id="bt-1",
    )

    manager.attach(runtime)
    assert len(added) == 1
    assert {job["id"].rsplit(":", 1)[-1] for job in added} == {"morning"}
    assert all(job["max_instances"] == 1 for job in added)
    assert store.get_run(runtime.runtime_id) is not None
    assert store.get_shadow_state(runtime.runtime_id)["cash"] == 100000.0

    manager.detach(runtime.runtime_id)
    assert fake_scheduler.remove_job.call_count == 1


def test_attach_ignores_backtest_runtime(tmp_path, monkeypatch):
    import quantide.service.strategy_tasks as module

    monkeypatch.setattr(module, "tracking_store", TrackingStore(tmp_path / "t.db"))
    added = []
    monkeypatch.setattr(module.scheduler, "add_job", lambda *args, **kwargs: added.append(kwargs))
    manager = StrategyTaskManager()
    manager.attach(
        SimpleNamespace(
            runtime_id="backtest:bt-1",
            portfolio_id="bt-1",
            mode="backtest",
            status="finished",
            config={},
            broker=None,
        )
    )
    assert added == []


def test_sync_completion_drives_eod_shadow_pass(tmp_path, monkeypatch):
    import datetime

    import quantide.service.strategy_tasks as module

    monkeypatch.setattr(module, "tracking_store", TrackingStore(tmp_path / "t.db"))
    manager = StrategyTaskManager()
    manager._attached.add("paper:one")
    monkeypatch.setattr(module, "market_now", lambda: datetime.datetime(2026, 6, 1, 18, 45))
    monkeypatch.setattr(module.calendar, "is_trade_day", lambda now: str(now)[:10] == "2026-06-01")
    run = MagicMock()
    monkeypatch.setattr(manager, "run_eod", run)

    manager._on_sync_completed({"completed": True, "status": "partial"})
    run.assert_called_once_with("paper:one")
    run.reset_mock()
    manager._on_sync_completed({"completed": False, "status": "blocked"})
    run.assert_not_called()
    monkeypatch.setattr(module, "market_now", lambda: datetime.datetime(2026, 6, 6, 18, 45))
    manager._on_sync_completed({"completed": True, "status": "completed"})
    run.assert_not_called()


def test_run_shadow_writes_daily_snapshot(tmp_path, monkeypatch):
    import datetime

    import polars as pl

    import quantide.service.shadow_broker as shadow_module
    import quantide.service.strategy_runtime as runtime_module
    import quantide.service.strategy_tasks as module
    from quantide.service.discovery import strategy_loader

    class _Bars:
        @staticmethod
        def get_bars_in_range(start, end=None, assets=None, adjust=None, eager_mode=True):
            return pl.DataFrame(
                {
                    "date": [datetime.date(2026, 10, 27)],
                    "asset": ["000001.SZ"],
                    "open": [10.0],
                    "high": [10.5],
                    "low": [9.8],
                    "close": [10.0],
                    "volume": [1000000.0],
                    "amount": [10_000_000.0],
                    "adjust": [1.0],
                    "is_st": [False],
                    "up_limit": [11.0],
                    "down_limit": [9.0],
                }
            )

    class _DummyStrategy:
        def __init__(self, broker, config):
            self.broker = broker

        async def init(self):
            return None

        async def on_bar(self, tm):
            await self.broker.buy_amount("000001.SZ", 10000)

    monkeypatch.setattr(shadow_module, "daily_bars", _Bars())
    monkeypatch.setattr(
        strategy_loader,
        "load_from_cache",
        lambda: {"Dummy": _DummyStrategy},
    )
    store = TrackingStore(tmp_path / "track.db")
    monkeypatch.setattr(module, "tracking_store", store)
    monkeypatch.setattr(runtime_module, "tracking_store", store)
    monkeypatch.setattr("quantide.service.runtime_proxies.tracking_store", store)
    store.ensure_run("paper:p1", "p1", start_date=datetime.date(2026, 10, 27))
    store.save_shadow_state("paper:p1", "p1", cash=100000.0, positions=[])
    manager = StrategyTaskManager()
    runtime = SimpleNamespace(
        runtime_id="paper:p1",
        portfolio_id="p1",
        mode="paper",
        status="running",
        strategy_name="Dummy",
        config={
            "fill_timing": "auction_close",
            "commission": 1e-4,
            "stamp_duty": 5e-4,
            "transfer_fee": 1e-5,
            "min_commission": 5.0,
            "slippage_pct": 0.0,
        },
        principal=100000.0,
        broker=_Broker(),
    )

    result = manager._run_shadow(runtime, datetime.date(2026, 10, 27))
    assert result is not None
    assert result["nav"] > 0
    rows = store.list_daily(runtime_id="paper:p1", source="dry_run")
    assert len(rows) == 1
    assert rows[0]["trades"]


@pytest.mark.parametrize("fill_config", [{"fill_timing": "next_open"}, {"fill_mode": "next_open"}])
@pytest.mark.parametrize("live_open", [False, True])
def test_next_open_shadow_queues_then_fills_at_target_open(
    tmp_path, monkeypatch, fill_config, live_open
):
    import datetime

    import polars as pl

    import quantide.service.shadow_broker as shadow_module
    import quantide.service.strategy_runtime as runtime_module
    import quantide.service.strategy_tasks as module
    from quantide.service.discovery import strategy_loader

    class _Bars:
        @staticmethod
        def get_bars_in_range(start, end=None, assets=None, adjust=None, eager_mode=True):
            return pl.DataFrame(
                {
                    "date": [start],
                    "asset": ["000001.SZ"],
                    "open": [20.0],
                    "high": [20.5],
                    "low": [19.8],
                    "close": [21.0],
                    "volume": [1000000.0],
                    "amount": [20_000_000.0],
                    "adjust": [1.0],
                    "is_st": [False],
                    "up_limit": [22.0],
                    "down_limit": [18.0],
                }
            )

    class _DummyStrategy:
        def __init__(self, broker, config):
            self.broker = broker

        async def init(self):
            return None

        async def on_bar(self, tm):
            await self.broker.buy_amount("000001.SZ", 10000)

    monkeypatch.setattr(shadow_module, "daily_bars", _Bars())
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"Dummy": _DummyStrategy})
    store = TrackingStore(tmp_path / "track.db")
    monkeypatch.setattr(module, "tracking_store", store)
    monkeypatch.setattr(runtime_module, "tracking_store", store)
    monkeypatch.setattr("quantide.service.runtime_proxies.tracking_store", store)
    store.ensure_run("paper:p1", "p1", start_date=datetime.date(2026, 10, 27))
    store.save_shadow_state("paper:p1", "p1", cash=100000.0, positions=[])
    manager = StrategyTaskManager()
    runtime = SimpleNamespace(
        runtime_id="paper:p1",
        portfolio_id="p1",
        strategy_name="Dummy",
        strategy_id="s1",
        mode="paper",
        status="running",
        interval="1d",
        config={**fill_config, "slippage_pct": 0.0},
        principal=100000.0,
    )

    assert manager._run_shadow(runtime, datetime.date(2026, 10, 27)) is not None
    pending = store.list_next_open_intents(runtime_id="paper:p1:shadow")
    assert len(pending) == 1
    assert pending[0]["status"] == "pending"

    target = datetime.date(2026, 10, 28)
    if live_open:
        runtime.broker = SimpleNamespace(
            opening_snapshot=lambda *_: SimpleNamespace(open=20.0, price=20.5),
            _get_price_limits=lambda _: (18.0, 22.0),
        )
        monkeypatch.setattr(manager, "_runtime", lambda _: runtime)
        stamp = datetime.datetime.combine(target, datetime.time(9, 30, 30))
        assert manager.run_shadow_next_open("paper:p1", stamp) == 1
        assert manager.run_shadow_next_open("paper:p1", stamp) == 0
        provisional = store.get_shadow_state("paper:p1")
        assert provisional["positions"][0]["shares"] == 400
        assert provisional["positions"][0]["avail"] == 0
    assert manager._run_shadow(runtime, target) is not None
    assert store.list_next_open_intents(runtime_id="paper:p1:shadow", target_date=target) == []
    state = store.get_shadow_state("paper:p1")
    assert state is not None and state["cash"] < 100000.0
    rows = store.list_daily(runtime_id="paper:p1", source="dry_run")
    assert rows[-1]["trades"][0]["price"] == 20.0
    assert len(rows[-1]["trades"]) == 1
    if live_open:
        assert state["cash"] == provisional["cash"]
        assert state["positions"][0]["shares"] == 400
        assert state["positions"][0]["avail"] == 0


def test_attach_30m_registers_intraday_job(tmp_path, monkeypatch):
    import quantide.service.strategy_tasks as module

    store = TrackingStore(tmp_path / "track-30m.db")
    monkeypatch.setattr(module, "tracking_store", store)
    added = []
    monkeypatch.setattr(module.scheduler, "add_job", lambda *args, **kwargs: added.append(kwargs))
    monkeypatch.setattr(module.scheduler.scheduler, "get_job", lambda _: None)
    manager = StrategyTaskManager()
    runtime = SimpleNamespace(
        runtime_id="paper:p1:Demo-30m",
        portfolio_id="p1",
        mode="paper",
        status="running",
        interval="30m",
        config={"fill_timing": "next_open"},
        principal=100000.0,
        broker=_Broker(),
    )

    manager.attach(runtime)
    assert {job["id"].rsplit(":", 1)[-1] for job in added} == {"morning", "30m"}
    intraday = next(job for job in added if job["id"].endswith(":30m"))
    assert intraday["hour"] == "10-11,13-15"
    assert intraday["minute"] == "0,30"
    run = store.get_run(runtime.runtime_id)
    assert run is not None and run["bar_interval"] == "30m"

    manager.detach(runtime.runtime_id)
    assert manager._intraday_attached == set()


def test_30m_eod_writes_daily_summary_from_bars(tmp_path, monkeypatch):
    import datetime

    import quantide.service.strategy_tasks as module

    store = TrackingStore(tmp_path / "track-summary.db")
    monkeypatch.setattr(module, "tracking_store", store)
    day = datetime.date(2026, 10, 27)
    store.ensure_run("paper:p1", "p1", start_date=day, fill_timing="next_open", bar_interval="30m")
    for hour, minute, nav in ((14, 30, 100100.0), (15, 0, 100200.0)):
        store.save_bar(
            runtime_id="paper:p1",
            portfolio_id="p1",
            bar_slot=f"{day.isoformat()}T{hour:02d}:{minute:02d}:00+08:00",
            bar_interval="30m",
            source="dry_run",
            nav=nav,
            cash=90000.0,
            market_value=nav - 90000.0,
            positions=[{"asset": "000001.SZ", "shares": 1000}],
            trades=[{"asset": "000001.SZ", "shares": 100}],
        )
    manager = StrategyTaskManager()
    runtime = SimpleNamespace(
        runtime_id="paper:p1",
        portfolio_id="p1",
        mode="paper",
        status="running",
        interval="30m",
        config={"fill_timing": "next_open"},
        principal=100000.0,
        broker=_Broker(),
    )
    monkeypatch.setattr(manager, "_runtime", lambda _: runtime)
    monkeypatch.setattr(manager, "_trading_day", lambda: day)
    monkeypatch.setattr(manager, "run_30m", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(manager, "_ensure_model", lambda *_args, **_kwargs: None)

    manager.run_eod(runtime.runtime_id)
    daily = store.list_daily(runtime_id=runtime.runtime_id, source="dry_run")
    assert len(daily) == 1
    assert daily[0]["nav"] == 100200.0
    assert daily[0]["bar_interval"] == "30m"
    assert len(daily[0]["trades"]) == 2


@pytest.mark.asyncio
async def test_attach_after_0925_in_active_loop_executes_next_open_once(tmp_path, monkeypatch):
    import datetime
    import warnings
    from unittest.mock import AsyncMock

    import quantide.service.strategy_runtime as runtime_module
    import quantide.service.strategy_tasks as module
    from quantide.core.ports.broker import ExecutionResult

    store = TrackingStore(tmp_path / "track-active-loop.db")
    monkeypatch.setattr(module, "tracking_store", store)
    monkeypatch.setattr(module.scheduler, "add_job", lambda *args, **kwargs: None)
    monkeypatch.setattr(module.scheduler.scheduler, "get_job", lambda _: None)

    day = datetime.date(2026, 10, 28)
    now_after_open = datetime.datetime(2026, 10, 28, 10, 15, 0)
    monkeypatch.setattr(module, "market_now", lambda: now_after_open)
    monkeypatch.setattr(
        module,
        "datetime",
        SimpleNamespace(
            datetime=SimpleNamespace(now=lambda: now_after_open),
            time=datetime.time,
            date=datetime.date,
            timedelta=datetime.timedelta,
        ),
    )

    broker = SimpleNamespace(
        cash=100000.0,
        positions={},
        supports_idempotent_orders=True,
        buy_amount=AsyncMock(return_value=ExecutionResult(qt_oid="accepted")),
    )
    runtime = SimpleNamespace(
        runtime_id="paper:p1:s1",
        portfolio_id="p1",
        strategy_name="Dummy",
        strategy_id="s1",
        mode="paper",
        status="running",
        interval="1d",
        config={"fill_mode": "next_open"},
        principal=100000.0,
        broker=broker,
        source_backtest_portfolio_id="bt-1",
    )
    other_runtime = SimpleNamespace(
        runtime_id="paper:p2:s2",
        portfolio_id="p2",
        mode="paper",
        status="running",
        interval="1d",
        config={"fill_mode": "next_open"},
        broker=SimpleNamespace(cash=100000.0, positions={}, supports_idempotent_orders=True),
    )

    store.enqueue_next_open_intent(
        runtime_id="paper:p1:s1",
        portfolio_id="p1",
        strategy_id="s1",
        signal_date=datetime.date(2026, 10, 27),
        target_date=day,
        method="buy_amount",
        args=["000001.SZ", 10000.0],
        kwargs={"price": 0},
        intent_key="intent-p1",
    )
    store.enqueue_next_open_intent(
        runtime_id="paper:p2:s2",
        portfolio_id="p2",
        strategy_id="s2",
        signal_date=datetime.date(2026, 10, 27),
        target_date=day,
        method="buy_amount",
        args=["600036.SH", 20000.0],
        kwargs={"price": 0},
        intent_key="intent-p2",
    )

    mgr = runtime_module.StrategyRuntimeManager(tracking=store)
    mgr._strategy_runtimes = {"paper:p1:s1": runtime, "paper:p2:s2": other_runtime}
    monkeypatch.setattr(runtime_module, "strategy_runtime_manager", mgr)

    task_mgr = StrategyTaskManager()
    monkeypatch.setattr(
        task_mgr,
        "_runtime",
        lambda rid: (
            runtime if rid == "paper:p1:s1" else (other_runtime if rid == "paper:p2:s2" else None)
        ),
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        task_mgr.attach(runtime)
        task = task_mgr._next_open_tasks.get("paper:p1:s1")
        assert task is not None
        assert await task == 1

    broker.buy_amount.assert_awaited_once()
    assert store.list_next_open_intents(runtime_id="paper:p1:s1", status="pending") == []
    assert len(store.list_next_open_intents(runtime_id="paper:p1:s1", status="processed")) == 1
    assert len(store.list_next_open_intents(runtime_id="paper:p2:s2", status="pending")) == 1

    # Re-running after completion is idempotent and does not submit again.
    second = task_mgr.run_next_open("paper:p1:s1", now_after_open)
    if second is not None:
        assert await second == 0
    assert broker.buy_amount.await_count == 1
    task_mgr.detach("paper:p1:s1")


@pytest.mark.asyncio
async def test_run_next_open_in_active_loop_surfaces_failure_and_cleans_on_shutdown(monkeypatch):
    import asyncio
    import datetime

    import quantide.service.strategy_runtime as runtime_module
    from quantide.service.background import stop_background

    async def _explode(_runtime_id, _now=None):
        raise RuntimeError("broker gateway unreachable")

    monkeypatch.setattr(
        runtime_module.strategy_runtime_manager, "process_next_open_intents", _explode
    )
    task_mgr = StrategyTaskManager()
    monkeypatch.setattr(
        task_mgr,
        "_runtime",
        lambda rid: SimpleNamespace(runtime_id=rid, status="running"),
    )

    task = task_mgr.run_next_open("paper:p1:err", datetime.datetime(2026, 10, 28, 10, 0))
    assert task is not None
    with pytest.raises(RuntimeError, match="broker gateway unreachable"):
        await task
    assert isinstance(task.exception(), RuntimeError)
    assert "broker gateway unreachable" in str(task.exception())
    assert "paper:p1:err" not in task_mgr._next_open_tasks

    # Pending tasks are also cancelled cleanly on shutdown / detach.
    started = asyncio.Event()
    gate = asyncio.Event()

    async def _blocked(_runtime_id, _now=None):
        started.set()
        await gate.wait()
        return 0

    monkeypatch.setattr(
        runtime_module.strategy_runtime_manager, "process_next_open_intents", _blocked
    )
    task2 = task_mgr.run_next_open("paper:p1:stop", datetime.datetime(2026, 10, 28, 10, 0))
    assert task2 is not None
    await started.wait()
    # Second trigger for same runtime does not start a duplicate task.
    assert task_mgr.run_next_open("paper:p1:stop", datetime.datetime(2026, 10, 28, 10, 0)) is task2
    await stop_background()
    assert task2.cancelled()


def test_run_next_open_cron_sync_path_drains_intents(tmp_path, monkeypatch):
    import datetime
    from unittest.mock import AsyncMock

    import quantide.service.strategy_runtime as runtime_module
    import quantide.service.strategy_tasks as module
    from quantide.core.ports.broker import ExecutionResult

    store = TrackingStore(tmp_path / "track-sync.db")
    monkeypatch.setattr(module, "tracking_store", store)
    day = datetime.date(2026, 10, 28)
    broker = SimpleNamespace(
        supports_idempotent_orders=True,
        buy_amount=AsyncMock(return_value=ExecutionResult(qt_oid="accepted")),
    )
    runtime = SimpleNamespace(
        runtime_id="paper:p1:cron",
        portfolio_id="p1",
        mode="paper",
        status="running",
        interval="1d",
        broker=broker,
    )
    store.enqueue_next_open_intent(
        runtime_id="paper:p1:cron",
        portfolio_id="p1",
        strategy_id="s1",
        signal_date=datetime.date(2026, 10, 27),
        target_date=day,
        method="buy_amount",
        args=["000001.SZ", 10000.0],
        kwargs={"price": 0},
        intent_key="intent-cron",
    )
    mgr = runtime_module.StrategyRuntimeManager(tracking=store)
    mgr._strategy_runtimes = {"paper:p1:cron": runtime}
    monkeypatch.setattr(runtime_module, "strategy_runtime_manager", mgr)

    task_mgr = StrategyTaskManager()
    monkeypatch.setattr(
        task_mgr, "_runtime", lambda rid: runtime if rid == "paper:p1:cron" else None
    )

    assert task_mgr.run_next_open("paper:p1:cron", datetime.datetime(2026, 10, 28, 9, 25)) is None
    broker.buy_amount.assert_awaited_once()
    assert store.list_next_open_intents(runtime_id="paper:p1:cron", status="pending") == []
    assert len(store.list_next_open_intents(runtime_id="paper:p1:cron", status="processed")) == 1


def test_shadow_records_failed_signal_when_strategy_class_missing_or_load_fails(
    tmp_path, monkeypatch
):
    """R-10/Batch-3: shadow tasks refuse missing/errored strategy classes and record FAILED."""
    import datetime

    import quantide.service.discovery as discovery_mod
    import quantide.service.strategy_tasks as module
    from quantide.service.strategy_signals import FAILED, SHADOW, store_for

    store = TrackingStore(tmp_path / "shadow-err.db")
    monkeypatch.setattr(module, "tracking_store", store)
    day = datetime.date(2026, 10, 28)
    runtime = SimpleNamespace(
        runtime_id="paper:p1:missing",
        portfolio_id="p1",
        strategy_name="MissingStrategy",
        strategy_id="s-missing",
        mode="paper",
        status="running",
        interval="1d",
        symbols=["000001.SZ"],
        config={"fill_mode": "next_open"},
        principal=100_000.0,
        broker=None,
    )
    store.ensure_run(
        runtime.runtime_id,
        "p1",
        start_date=day,
        fill_timing="next_open",
        bar_interval="1d",
    )
    store.enqueue_next_open_intent(
        runtime_id=f"{runtime.runtime_id}:shadow",
        portfolio_id="p1",
        strategy_id="s-missing",
        signal_date=datetime.date(2026, 10, 27),
        target_date=day,
        method="buy_amount",
        args=["000001.SZ", 1000.0],
        kwargs={},
        intent_key="shadow-intent-1",
    )
    from quantide.service.shadow_broker import ShadowBroker as _RealShadowBroker

    broker_built: list[dict[str, object]] = []

    class _SpyShadowBroker(_RealShadowBroker):
        def __init__(self, **kw):
            broker_built.append(kw)
            super().__init__(**kw)

    monkeypatch.setattr(module, "ShadowBroker", _SpyShadowBroker)

    mgr = StrategyTaskManager()
    monkeypatch.setattr(mgr, "_runtime", lambda rid: runtime if rid == runtime.runtime_id else None)

    def _raise_load():
        raise RuntimeError("loader boom")

    monkeypatch.setattr(discovery_mod.strategy_loader, "load_from_cache", _raise_load)
    assert mgr._run_shadow(runtime, day) is None
    assert broker_built == []

    signal = store_for(store.path).get(
        runtime.runtime_id, source=SHADOW, slot=day.isoformat(), bar_interval="1d"
    )
    assert signal is not None
    assert signal.status == FAILED
    assert "MissingStrategy" in signal.error or "loader boom" in signal.error

    monkeypatch.setattr(discovery_mod.strategy_loader, "load_from_cache", lambda: {})
    assert mgr._run_shadow(runtime, day) is None
    monkeypatch.setattr(mgr, "_trading_day", lambda: day)
    mgr.run_morning(runtime.runtime_id)
    assert broker_built == []
    assert store.list_next_open_intents(
        runtime_id=f"{runtime.runtime_id}:shadow", target_date=day, status="pending"
    )

    missing_signal = store_for(store.path).get(
        runtime.runtime_id, source=SHADOW, slot=day.isoformat(), bar_interval="1d"
    )
    assert missing_signal is not None
    assert missing_signal.status == FAILED
    assert "MissingStrategy" in missing_signal.error


def test_daily_notification_excludes_minutes_and_avoids_job_duplicate(monkeypatch):
    import datetime

    import quantide.service.strategy_tasks as module

    manager = StrategyTaskManager()
    manager._attached.update({"day", "minute"})
    manager._intraday_attached.add("minute")
    now = datetime.datetime(2026, 6, 1, 18)
    monkeypatch.setattr(module, "market_now", lambda: now)
    monkeypatch.setattr(manager, "_trading_day", lambda _: now.date())
    run = MagicMock()
    monkeypatch.setattr(manager, "run_eod", run)
    manager._on_sync_completed({"completed": True, "stage": "daily_bars", "day": "2026-06-01"})
    run.assert_called_once_with("day")
    run.reset_mock()
    manager._on_sync_completed({"completed": True, "job_id": "daily_bars_sync"})
    run.assert_called_once_with("minute")
