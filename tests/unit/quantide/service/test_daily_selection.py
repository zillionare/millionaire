"""Recovery across a closed weekend with actual tracking and intent storage."""

import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from quantide.data.models.calendar import calendar
from quantide.service import shadow_broker, strategy_runtime, strategy_tasks
from quantide.service.daily_selection import _paper_view, overnight_day
from quantide.service.data_readiness import data_readiness_monitor
from quantide.service.discovery import strategy_loader
from quantide.service.runtime_models import StrategyRuntime
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import store_for
from quantide.service.strategy_tracking import TrackingStore

FRIDAY = dt.date(2024, 1, 5)
MONDAY = dt.datetime(2024, 1, 8, 8)
SYMBOL = "000001.SZ"
RID = "paper:p1"


@pytest.fixture(autouse=True)
def _calendar(asset_dir):
    calendar.load(asset_dir / "baseline_calendar.parquet")


def test_recovery_window_is_bounded_by_the_next_auction(monkeypatch):
    assert overnight_day(dt.datetime(2024, 1, 6, 20)) == FRIDAY
    assert overnight_day(MONDAY.replace(hour=9, minute=14)) == FRIDAY
    assert overnight_day(MONDAY.replace(hour=9, minute=15)) is None
    assert overnight_day(MONDAY.replace(hour=18)) is None
    monkeypatch.setattr(calendar, "day_shift", lambda day, n: FRIDAY)
    assert overnight_day(MONDAY) is None


class Demo:
    def __init__(self, broker, config):
        self.broker = broker

    async def init(self):
        pass

    async def on_bar(self, tm):
        assert tm == dt.datetime.combine(FRIDAY, dt.time(15))
        self._decision = {
            "signal_date": tm.date().isoformat(),
            "data_cutoff": tm.date().isoformat(),
            "status": "ready",
            "targets": [SYMBOL],
            "candidates": [{"asset": SYMBOL}],
        }
        await self.broker.buy_amount(SYMBOL, 10000, order_time=tm)


@pytest.mark.parametrize("trigger", ["startup", "event", "morning"])
def test_overnight_selection_survives_restart_and_missed_notification(
    tmp_path, monkeypatch, trigger
):
    frame = pl.DataFrame(
        dict(
            date=[FRIDAY],
            asset=[SYMBOL],
            open=[10.0],
            high=[11.0],
            low=[9.0],
            close=[10.0],
            volume=[100000.0],
            adjust=[1.0],
        )
    )
    bars = SimpleNamespace(end=None, get_bars_in_range=lambda *a, **kw: frame)
    for module in (strategy_runtime, shadow_broker):
        monkeypatch.setattr(module, "daily_bars", bars)
    monkeypatch.setattr(data_readiness_monitor, "_daily_obj", lambda: bars)
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"Demo": Demo})
    store = TrackingStore(tmp_path / "track.db")
    manager = strategy_runtime.StrategyRuntimeManager(store)
    monkeypatch.setattr(strategy_runtime, "strategy_runtime_manager", manager)
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    monkeypatch.setattr(strategy_tasks, "msg_hub", Mock())
    monkeypatch.setattr(strategy_tasks, "market_now", lambda: MONDAY)
    scheduler = Mock()
    monkeypatch.setattr(strategy_tasks, "scheduler", scheduler)
    broker = SimpleNamespace(cash=100000.0, positions={})
    runtime = StrategyRuntime(
        RID,
        "paper",
        "Demo",
        "s",
        "p1",
        "sim",
        "running",
        {"fill_mode": "next_open"},
        principal=broker.cash,
        broker=broker,
    )
    manager._strategy_runtimes[RID] = runtime

    def tick():
        # A fresh session has no in-memory decision or runtime spec to deduplicate it.
        session = StrategySession(
            manager,
            runtime,
            Demo(broker, {}),
            [Mock()] if trigger == "morning" else [],
            broker,
            "1d",
            "next_open",
            (strategy_runtime.NextOpenBrokerProxy, None),
        )
        session.quotes = Mock()
        session.quotes.factors_ready.return_value = False
        asyncio.run(session.tick(MONDAY))
        assert session.strategy.broker is broker
        return session.last_decision

    jobs = strategy_tasks.StrategyTaskManager()
    jobs.attach(runtime)
    calls = {c.kwargs["id"].split(":")[-1]: c for c in scheduler.add_job.call_args_list}
    assert calls["morning"].kwargs["hour"] == 8 and calls["morning"].kwargs["minute"] == 0
    assert calls["recover"].args[1] == "date"
    assert store.get_run(RID)["start_date"] == FRIDAY.isoformat()
    if trigger == "startup":
        # Upgrade from an existing untouched T+1 anchor as seen on mini-two.
        store.update_run(RID, start_date=MONDAY.date().isoformat())
    assert tick() is None
    if trigger != "startup":
        calls["recover"].args[0](RID)
    assert not store.list_next_open_intents()
    bars.end = FRIDAY
    if trigger == "event":
        jobs._on_sync_completed({"completed": True, "status": "partial"})
    else:
        calls["recover" if trigger == "startup" else "morning"].args[0](RID)
    assert store.get_run(RID)["start_date"] == FRIDAY.isoformat()
    assert tick() == FRIDAY
    signals = store_for(store.path).list_for_slot(RID, slot=FRIDAY.isoformat())
    assert set(signals) == {"actual", "shadow"}
    assert signals["actual"].targets == signals["shadow"].targets == (SYMBOL,)
    jobs._on_sync_completed({"completed": True})
    jobs.run_morning(RID)
    assert tick() == FRIDAY
    rows = store.list_next_open_intents()
    assert len(rows) == 2
    assert {row["runtime_id"] for row in rows} == {RID, RID + ":shadow"}
    assert all(row["target_date"] == MONDAY.date().isoformat() for row in rows)
    assert store.latest_daily(RID, "dry_run")["trades"] == []
    assert not store.latest_daily(RID, "actual")


def test_recovery_uses_day_of_signal_for_adjusted_positions(tmp_path):
    store = TrackingStore(tmp_path / "track.db")
    broker = SimpleNamespace(cash=5.0, positions=[SimpleNamespace(dt=MONDAY.date())])
    runtime = StrategyRuntime(
        RID,
        "paper",
        "Demo",
        "s",
        "p1",
        "sim",
        "running",
        {"fill_mode": "next_open"},
        principal=100000.0,
        broker=broker,
    )
    session = SimpleNamespace(
        runtime=runtime, manager=SimpleNamespace(tracking_store=store), strategy=Demo(broker, {})
    )
    assert _paper_view(session, FRIDAY) is None
    store.save_daily(
        runtime_id=RID,
        portfolio_id="p1",
        source="actual",
        day=FRIDAY,
        cash=99000.0,
        nav=100000.0,
        market_value=1000.0,
        positions=[dict(asset=SYMBOL, shares=100, avail=100, price=10, mv=1000)],
    )
    view = _paper_view(session, FRIDAY)
    assert view.cash == 99000.0
    assert view.positions[SYMBOL].shares == 100
    assert view.positions[SYMBOL].dt == FRIDAY
    assert broker.cash == 5.0 and broker.positions[0].dt == MONDAY.date()


def test_weekend_maintenance_includes_the_latest_closed_friday():
    from quantide.service.maintenance import published_history_end

    saturday = dt.datetime(2024, 1, 6, 1)
    assert published_history_end(saturday.date(), now=saturday) == FRIDAY


def test_paper_universe_ignores_warmup_and_never_borrows_future_members(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from quantide.service import paper_universe
    from quantide.strategies.example import _ml_panel
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

    monkeypatch.setattr(paper_universe, "get_app_config_dir", lambda: tmp_path)
    picked = []

    def choose(strategy, day):
        picked.append(day)
        return [f"{day.day:06d}.SZ"]

    monkeypatch.setattr(_ml_panel, "_select_universe_now", choose)

    def instance():
        strategy = object.__new__(LightGBM1DStrategy)
        strategy._universe_assets = ["warmup"]
        strategy._cached_norm_panel = object()
        strategy._model_key = "same-model"
        strategy.custom_assets = None
        strategy.fill_timing = "next_open"
        strategy._universe_window_end = lambda day: day + dt.timedelta(days=3)
        return strategy

    actual, shadow = instance(), instance()
    runtime = SimpleNamespace(mode="paper", runtime_id=RID)
    bind = paper_universe.prepare_paper_universe
    bind(runtime, actual, FRIDAY)
    assert actual._universe_assets == ["000005.SZ"]
    assert actual._cached_norm_panel is None
    bind(runtime, shadow, FRIDAY)
    assert shadow._universe_assets == actual._universe_assets
    assert shadow._universe_assets is not actual._universe_assets
    restarted = instance()
    bind(runtime, restarted, MONDAY.date())
    assert restarted._universe_assets == actual._universe_assets
    tuesday = MONDAY.date() + dt.timedelta(days=1)
    bind(runtime, restarted, tuesday)
    assert restarted._universe_assets == ["000009.SZ"]
    bind(runtime, shadow, MONDAY.date())
    assert shadow._universe_assets == ["000005.SZ"]
    assert picked == [FRIDAY, tuesday]
    runtime.mode = "live"
    untouched = instance()
    bind(runtime, untouched, FRIDAY)
    assert untouched._universe_assets == ["warmup"]


@pytest.mark.parametrize("failure", ["missing", "error", "success"])
def test_recovery_isolates_live_model_and_backs_off(monkeypatch, failure):
    from quantide.service import daily_selection as ds

    class Replay:
        _model = "active"
        _model_ref = "active-ref"

        def prepare_replay_model(self, day):
            self._model = None
            self._model_ref = "historical"
            return failure != "missing"

    strategy = Replay()
    broker = SimpleNamespace(positions={SYMBOL: SimpleNamespace(dt=FRIDAY)})
    session = SimpleNamespace(
        interval="1d", queued=True, last_decision=None, retry_selection_at=None,
        strategy=strategy, runtime=SimpleNamespace(mode="paper", runtime_id=RID, broker=broker),
        manager=SimpleNamespace(_next_open_decision_day=lambda _: FRIDAY),
    )
    seen = []

    async def decide(moment, view):
        seen.append(session.strategy._model_ref)
        if failure == "error":
            raise RuntimeError("unavailable")

    session._daily_signal = decide
    monkeypatch.setattr(ds, "_paper_view", lambda *_: object())
    monkeypatch.setattr(ds, "_already_decided", lambda *_: False)
    for _ in range(2):
        asyncio.run(ds.recover_paper_selection(session, MONDAY))
    assert seen == ([] if failure == "missing" else ["historical"])
    assert session.strategy is strategy and strategy._model == "active"
    assert strategy._model_ref == "active-ref"
    assert session.retry_selection_at == MONDAY + dt.timedelta(minutes=1)


def test_future_latest_only_allows_dated_replay(monkeypatch):
    from quantide.service.shadow_support import can_replay_model

    runtime = SimpleNamespace(mode="paper", interval="1d", strategy_name="Demo",
                              config={"_model_key": "k", "fill_mode": "next_open"})
    store = Mock()
    store.metadata.return_value.effective_from = "2024-01-08"
    monkeypatch.setattr(strategy_loader, "load_from_cache", lambda: {"Demo": Demo})
    assert not can_replay_model(runtime, FRIDAY, store)
    monkeypatch.setattr(Demo, "prepare_replay_model", lambda self, day: True, raising=False)
    assert can_replay_model(runtime, FRIDAY, store)
    runtime.config["fill_mode"] = "cheat_on_close"
    assert not can_replay_model(runtime, FRIDAY, store)


def test_weekend_afternoon_sync_covers_friday_even_for_open_ended_range():
    from quantide.service.daily_selection import daily_ready_moment

    saturday = dt.datetime(2024, 1, 6, 17, 35)
    moment = daily_ready_moment(saturday, FRIDAY, saturday.date())
    assert moment.date() == FRIDAY and moment.hour == 15
    assert daily_ready_moment(saturday, saturday.date(), saturday.date()) is None


def test_a_skipped_early_recovery_does_not_consume_the_final_event(monkeypatch):
    monkeypatch.setattr(strategy_tasks, "msg_hub", Mock())
    manager = strategy_tasks.StrategyTaskManager()
    manager._attached.add(RID)
    manager._next_open_attached.add(RID)
    runtime = SimpleNamespace(mode="paper", status="running")
    monkeypatch.setattr(manager, "_runtime", lambda _: runtime)
    ready = False
    monkeypatch.setattr(data_readiness_monitor, "is_daily_ready", lambda _: ready)
    now = dt.datetime.combine(FRIDAY, dt.time(15, 5))
    monkeypatch.setattr(strategy_tasks, "market_now", lambda: now)
    run = Mock()
    monkeypatch.setattr(manager, "run_eod", run)
    manager._on_sync_completed({"completed": True, "stage": "daily_bars", "day": str(FRIDAY)})
    run.assert_not_called()
    ready = True
    now = now.replace(hour=17)
    manager._on_sync_completed({"completed": True, "job_id": "daily_bars_sync"})
    run.assert_called_once_with(RID)
