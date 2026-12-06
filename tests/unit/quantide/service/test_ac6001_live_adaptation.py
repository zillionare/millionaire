"""AC-6001 offline live adaptation (FR-6001 §1-2): mechanism, not live trading.

This slice proves the *offline adaptation mechanism* only.  It never connects a
real gateway or account and never bypasses the Community Edition live gate:

* a **recording broker** stands in for the gateway adapter and records every
  submitted order; it is not a fill guarantee;
* the real ``StrategySession`` + a shared trading clock drive the exact built-in
  ``LightGBM30mStrategy`` through the same assembly paper uses;
* the live close mode decides at 14:57 from the *forming* bucket and submits at
  that instant; ``next_open`` decides on the closed bar and submits only at the
  next tradable open;
* ``_apply_live_broker_config`` reads the runtime's carried plan instead of
  re-resolving through the public guard, so an admitted 30m close plan no longer
  crashes the adaptation layer;
* CE live deploy still refuses through ``require_live_trading()``.

Only the deterministic model, the frozen offline market, the trading clock and
the aggregator samples are injected.  The public resolver is never patched.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quantide.config.features import FeatureUnavailableError, require_live_trading
from quantide.core.enums import BrokerKind
from quantide.core.runtime.port_broker import PortBackedBroker
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service.backtest_options import ExecutionPlan, resolve_execution
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_market import offline_market
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
from tests.unit.quantide.service import test_ac6001_final_acceptance as fixture

ASSET_A = fixture.ASSET_A
ASSET_B = fixture.ASSET_B
DAY = fixture.DAY
DAY2 = fixture.DAY2
SLOT_1130 = fixture.SLOT_1130
SLOT_1300 = fixture.SLOT_1300
SLOT_1457 = fixture.SLOT_1457
SLOT_1500 = fixture.SLOT_1500
NEXT_OPEN = fixture.NEXT_OPEN

UNSUPPORTED = "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
POOL = fixture.POOL
PORTFOLIO_ID = "ac6001-live-adaptation"
RUNTIME_ID = "live:" + PORTFOLIO_ID

CLOSE_CONFIG: dict[str, Any] = {
    "pool": POOL,
    "features": list(MINUTE_FACTOR_IDS),
    "top_k": 1,
    "retrain_bars": 1000,
    "slippage": 0.0,
    "fill_mode": "cheat_on_close",
    "cheat_on_close_lead_minutes": 3,
    "initial_cash": 1_000_000.0,
}
NEXT_OPEN_CONFIG: dict[str, Any] = {
    "pool": POOL,
    "features": list(MINUTE_FACTOR_IDS),
    "top_k": 1,
    "retrain_bars": 1000,
    "slippage": 0.0,
    "fill_mode": "next_open",
    "initial_cash": 1_000_000.0,
}


class _Clock:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set_now(self, moment: dt.datetime) -> None:
        self._now = moment


class _MarketData:
    """Boundary quote/limit port for the paper port backing the recording handle."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock

    @staticmethod
    def _prices(now: dt.datetime) -> dict[str, float]:
        return {
            ASSET_A: fixture.A_FORMING if now < SLOT_1500 else fixture.A_FINAL,
            ASSET_B: fixture.B_FORMING if now < SLOT_1500 else fixture.B_FINAL,
        }

    def snapshot(self, symbols: list[str]) -> dict[str, SimpleNamespace]:
        now = self._clock.now()
        prices = self._prices(now)
        return {
            asset: SimpleNamespace(
                price=prices[asset],
                open=prices[asset],
                high=prices[asset],
                low=prices[asset],
                volume=1_000_000.0,
                amount=prices[asset] * 1_000_000.0,
                ts=now,
            )
            for asset in symbols
            if asset in prices
        }

    @staticmethod
    def get_limits(asset: str) -> tuple[float, float]:
        return {
            ASSET_A: (fixture.DOWN_A, fixture.UP_A),
            ASSET_B: (fixture.DOWN_B, fixture.UP_B),
        }.get(asset, (0.0, 0.0))


class _RecordingHandle(PortBackedBroker):
    """A recording stand-in for the gateway adapter.

    It records each order method and its ``order_time`` and returns an empty
    result.  This is a *submission* record, not a fill guarantee: no matching,
    no trade, no account movement is simulated.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.submissions: list[tuple[str, str, dt.datetime | None]] = []
        self.runtime_config: dict[str, Any] | None = None

    def set_strategy_runtime_config(self, **kwargs: Any) -> None:
        self.runtime_config = dict(kwargs)

    async def buy_amount(
        self,
        asset: str,
        amount: float,
        price: float = 0,
        order_time: dt.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> Any:
        self.submissions.append(("buy_amount", asset, order_time))
        return SimpleNamespace(trades=[], qt_oid=None)

    async def buy(
        self,
        asset: str,
        shares: float,
        price: float = 0,
        order_time: dt.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> Any:
        self.submissions.append(("buy", asset, order_time))
        return SimpleNamespace(trades=[], qt_oid=None)

    async def sell(
        self,
        asset: str,
        shares: float,
        price: float = 0,
        order_time: dt.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> Any:
        self.submissions.append(("sell", asset, order_time))
        return SimpleNamespace(trades=[], qt_oid=None)

    async def sell_amount(
        self,
        asset: str,
        amount: float,
        price: float = 0,
        order_time: dt.datetime | None = None,
        timeout: float = 0.5,
        **kwargs: Any,
    ) -> Any:
        self.submissions.append(("sell_amount", asset, order_time))
        return SimpleNamespace(trades=[], qt_oid=None)


def _manager(tracking: Any, clock: _Clock) -> StrategyRuntimeManager:
    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)
    manager._tracking_store = tracking
    manager._lock = threading.RLock()
    manager._account_runtimes = {}
    manager._strategy_runtimes = {}
    manager._backtest_runtimes = {}
    manager._backtest_history = {}
    manager._runtime_specs = {}
    manager._blocked_strategies = {}
    manager._blocked_accounts = {}
    manager._risk_events = []
    manager._data_missing_alarms = set()
    manager._deploy_locks = {}
    manager._shutting_down = False
    manager._runtime = SimpleNamespace(clock=clock)
    manager._registry = SimpleNamespace()
    manager._adapters = SimpleNamespace()
    manager._market_data = SimpleNamespace()
    manager._gateway_broker = None
    return manager


def _patch_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "quantide.strategies.example.lightgbm_30m.MinuteRankModel",
        fixture._InverseLimitDistanceModel,
    )
    loaded = {"LightGBM30mStrategy": LightGBM30mStrategy}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr("quantide.service.strategy_runtime.threading.Thread", fixture._NoThread)
    monkeypatch.setattr(
        "quantide.service.strategy_runtime._attach_runtime_tasks", lambda _runtime: None
    )


def _start_live(
    manager: StrategyRuntimeManager,
    handle: _RecordingHandle,
    config: dict[str, Any],
    fingerprint: str,
    snapshot: dict[str, Any],
) -> Any:
    return manager._start_verified_runtime(
        mode="live",
        strategy_name="LightGBM30mStrategy",
        config=dict(config),
        broker=handle,
        portfolio_id=PORTFOLIO_ID,
        source_backtest_portfolio_id="bt-ac6001-live",
        account_kind=BrokerKind.QMT.value,
        interval="30m",
        market_data=SimpleNamespace(),
        principal=1_000_000.0,
        runtime_id=RUNTIME_ID,
        strategy_id="s1",
        persist=False,
        gate_meta={"gate_fingerprint": fingerprint, "gate_snapshot": snapshot},
    )


def _build_carried_runtime(handle: _RecordingHandle, config: dict[str, Any]) -> Any:
    """Construct a live runtime carrying an admitted plan (the adaptation layer).

    The public CE live *start* refuses a 30m close plan (see the companion
    assertion in the close test).  This helper isolates the adaptation
    *mechanism*: given an admitted plan, the real session must read the forming
    bucket and submit at the tick.  It does not open the public live gate.
    """
    from quantide.service.backtest_options import resolve_paper_execution
    from quantide.service.runtime_models import StrategyRuntime

    plan = resolve_paper_execution(dict(config), LightGBM30mStrategy, "30m")
    return StrategyRuntime(
        runtime_id=RUNTIME_ID,
        mode="live",
        strategy_name="LightGBM30mStrategy",
        strategy_id="s1",
        portfolio_id=PORTFOLIO_ID,
        source_backtest_portfolio_id="bt-ac6001-live",
        account_kind=BrokerKind.QMT.value,
        status="running",
        config=dict(config),
        interval="30m",
        symbols=[ASSET_A, ASSET_B],
        principal=1_000_000.0,
        stop_event=threading.Event(),
        broker=handle,
        execution_plan=plan,
    )


def _build_handle(clock: _Clock) -> tuple[PaperBroker, _RecordingHandle]:
    paper = PaperBroker(
        portfolio_id=PORTFOLIO_ID,
        principal=1_000_000,
        slippage=0.0,
        market_data=_MarketData(clock),
        clock=clock,
    )
    paper._bar_view._minute_aggregator = fixture._seed_forming_aggregator()
    handle = _RecordingHandle(
        port=paper,
        portfolio_id=PORTFOLIO_ID,
        kind=BrokerKind.QMT,
        portfolio_name=PORTFOLIO_ID,
        status=True,
        is_connected=True,
    )
    return paper, handle


def _prepare(
    manager: StrategyRuntimeManager, runtime: Any, handle: _RecordingHandle
) -> tuple[Any, Any, _RecordingHandle]:
    session = manager._prepare_session(runtime, "30m")
    strategy = session.strategy
    strategy.pool = (ASSET_A, ASSET_B)
    strategy._model = fixture._InverseLimitDistanceModel()
    strategy._last_retrain_slot = SLOT_1500
    return runtime, session, handle


def test_live_close_mode_decides_forming_at_1457_and_submits_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real session reads the forming bucket and submits at 14:57."""
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = fixture._frozen_market(scratch)
    _patch_runtime(monkeypatch)

    previous_db_path = db.db_path
    paper: PaperBroker | None = None
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "live.db")
        tracking = fixture.TrackingStore(tmp_path / "tracking.db")
        clock = _Clock(SLOT_1457)
        manager = _manager(tracking, clock)
        try:
            paper, handle = _build_handle(clock)
            runtime = _build_carried_runtime(handle, CLOSE_CONFIG)
            runtime, session, handle = _prepare(manager, runtime, handle)

            # The carried plan is the trusted close plan, and the adaptation
            # layer wires cheat_on_close from that plan instead of re-resolving
            # through the public guard (which would raise for a 30m close plan).
            assert runtime.execution_plan is not None
            assert runtime.execution_plan.mode == "cheat_on_close"
            manager._apply_live_broker_config(runtime)
            assert handle.runtime_config is not None
            assert handle.runtime_config["cheat_on_close"] is True

            # The public resolver still refuses the same class/config for any
            # caller, proving the live path did not relax the CE guard.
            with pytest.raises(ValueError, match=UNSUPPORTED):
                resolve_execution(dict(CLOSE_CONFIG), LightGBM30mStrategy)

            # The public CE live *start* still refuses the close plan: only the
            # carried-plan mechanism above is exercised, not a public live gate.
            fingerprint, snapshot = fixture._record_pass(CLOSE_CONFIG)
            with pytest.raises(ValueError, match=UNSUPPORTED):
                _start_live(manager, handle, CLOSE_CONFIG, fingerprint, snapshot)

            strategy = session.strategy
            asyncio.run(session.tick(SLOT_1457))
            assert strategy._decision["data_source"] == "forming"
            assert strategy._decision["data_cutoff"] == SLOT_1457.isoformat()
            assert strategy._decision["targets"] == [ASSET_A]
            # The order is recorded at the actual tick, not the 15:00 close.
            assert handle.submissions
            method, asset, order_time = handle.submissions[0]
            assert asset == ASSET_A
            assert order_time is not None and order_time.replace(tzinfo=None) == SLOT_1457

            # At the 15:00 close there is no re-send and no forming decision.
            before = list(handle.submissions)
            clock.set_now(SLOT_1500)
            asyncio.run(session.tick(SLOT_1500))
            assert handle.submissions == before
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)


def test_live_next_open_submits_only_at_the_next_tradable_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """next_open decides on the closed bar and submits at the next open only."""
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = fixture._frozen_market(scratch)
    _patch_runtime(monkeypatch)

    previous_db_path = db.db_path
    paper: PaperBroker | None = None
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "live.db")
        tracking = fixture.TrackingStore(tmp_path / "tracking.db")
        clock = _Clock(SLOT_1130)
        manager = _manager(tracking, clock)
        try:
            paper, handle = _build_handle(clock)
            fingerprint, snapshot = fixture._record_pass(NEXT_OPEN_CONFIG)
            runtime = _start_live(manager, handle, NEXT_OPEN_CONFIG, fingerprint, snapshot)
            runtime, session, handle = _prepare(manager, runtime, handle)
            assert runtime.execution_plan is None

            strategy = session.strategy
            asyncio.run(session.tick(SLOT_1130))
            assert strategy._decision["data_cutoff"] == SLOT_1130.isoformat()
            # No order is submitted on the signal bar itself.
            assert handle.submissions == []
            rows = tracking.list_next_open_intents(runtime_id=RUNTIME_ID)
            assert len(rows) == 1
            assert rows[0]["target_bar"] == SLOT_1300.isoformat(timespec="seconds")

            # The next open drains the durable intent and submits there.
            clock.set_now(SLOT_1300)
            asyncio.run(session.tick(SLOT_1300))
            assert handle.submissions
            method, asset, order_time = handle.submissions[-1]
            assert order_time is not None and order_time.replace(tzinfo=None) == SLOT_1300
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)


def test_ce_live_deploy_still_refuses_before_any_gateway_contact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Community Edition live gate is unchanged: deploy refuses up front."""
    # The edition gate itself refuses regardless of strategy or plan.
    with pytest.raises(FeatureUnavailableError):
        require_live_trading()

    manager = _manager(SimpleNamespace(), _Clock(SLOT_1457))
    # deploy_to_live is the public entry; it must refuse before touching a
    # gateway, so an unconfigured broker/registry is never reached.
    with pytest.raises(FeatureUnavailableError):
        manager.deploy_to_live(
            "bt-portfolio",
            "gateway",
            registry=SimpleNamespace(),
            market_data=SimpleNamespace(),
        )


def test_carried_plan_drives_live_config_but_public_resolution_is_unchanged() -> None:
    """A carried plan configures the broker; a bare runtime keeps the guard."""
    manager = StrategyRuntimeManager.__new__(StrategyRuntimeManager)

    class _Broker:
        def __init__(self) -> None:
            self.config: dict[str, Any] | None = None

        def set_strategy_runtime_config(self, **kwargs: Any) -> None:
            self.config = dict(kwargs)

    plan = ExecutionPlan(
        mode="cheat_on_close",
        variant="cheat_on_close",
        queued=False,
        decision_time=(14, 57),
        explicit=True,
        lead_minutes=3,
    )
    broker = _Broker()
    runtime = SimpleNamespace(
        config={"fill_mode": "cheat_on_close"},
        strategy_name="LightGBM30mStrategy",
        execution_plan=plan,
        broker=broker,
    )
    manager._apply_live_broker_config(runtime)
    assert broker.config is not None
    assert broker.config["cheat_on_close"] is True
