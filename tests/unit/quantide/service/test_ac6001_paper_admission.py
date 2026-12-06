"""AC-6001 paper admission: the built-in 30m strategy reaches its real paper entry.

This is the paper counterpart of the accepted backtest admission slice.  The
*exact* production class (``LightGBM30mStrategy``) is driven through the real
paper startup assembly:

* the restart gate re-verifies a real recorded PASS fingerprint (no market
  replay, no patched resolver);
* ``_start_verified_runtime`` resolves one trusted paper plan and stores it on
  the runtime;
* ``_prepare_session`` passes that same plan object to the strategy
  constructor, and the scheduler helper reads the same object;
* the real ``StrategySession`` / ``PaperBroker`` form the 15:00 bucket at 14:57,
  decide from the forming quote and submit one real order at the actual instant.

No execution plan is injected and ``resolve_execution`` is never patched.  Only
the deterministic model, the frozen offline market, the trading clock and the
aggregator samples are test-injected.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import BrokerKind
from quantide.core.runtime.port_broker import PortBackedBroker
from quantide.core.strategy import BaseStrategy
from quantide.data.datasets.wind_tunnel import Status
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service.backtest_options import (
    resolve_execution,
    resolve_paper_execution,
)
from quantide.service.minute_bar_aggregator import MinuteBarAggregator
from quantide.service.runtime_models import BacktestRun
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_gate import (
    canonical_backtest_config,
    paper_execution_gap,
    scope_for_local,
)
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_tasks import _attach_execution_plan
from quantide.service.strategy_tracking import TrackingStore
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyCheck,
    StrategyWindTunnelReport,
    scope_fingerprint,
)
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
DAY = dt.date(2024, 1, 2)
SLOT_1000 = dt.datetime(2024, 1, 2, 10, 0)
SLOT_1430 = dt.datetime(2024, 1, 2, 14, 30)
SLOT_1445 = dt.datetime(2024, 1, 2, 14, 45)
SLOT_1457 = dt.datetime(2024, 1, 2, 14, 57)
SLOT_1500 = dt.datetime(2024, 1, 2, 15, 0)

A_1430, A_FORMING, A_FINAL = 9.20, 9.35, 9.30
B_1430, B_FORMING, B_FINAL = 27.55, 27.40, 27.60
UP_A, DOWN_A = 10.33, 8.45
UP_B, DOWN_B = 30.60, 25.04

UNSUPPORTED = "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
POOL = [ASSET_A, ASSET_B, *[f"{index:06d}.SZ" for index in range(100, 118)]]
CONFIG: dict[str, Any] = {
    "pool": POOL,
    "features": list(MINUTE_FACTOR_IDS),
    "top_k": 1,
    "retrain_bars": 1000,
    "slippage": 0.0,
    "fill_mode": "cheat_on_close",
    "cheat_on_close_lead_minutes": 3,
    "initial_cash": 1_000_000.0,
}
PORTFOLIO_ID = "ac6001-paper-admission"
RUNTIME_ID = "paper:" + PORTFOLIO_ID


class _Clock:
    """Shared mutable exchange clock for the session and the paper broker."""

    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set_now(self, moment: dt.datetime) -> None:
        self._now = moment


class _MarketData:
    """Boundary quote/limit port for PaperBroker and LiveBarView."""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock

    @staticmethod
    def _prices(now: dt.datetime) -> dict[str, float]:
        return {
            ASSET_A: A_FORMING if now < SLOT_1500 else A_FINAL,
            ASSET_B: B_FORMING if now < SLOT_1500 else B_FINAL,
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
        return {ASSET_A: (DOWN_A, UP_A), ASSET_B: (DOWN_B, UP_B)}.get(asset, (0.0, 0.0))


class _LimitDistanceModel:
    """Deterministic ranker: nearer to the daily limit is better."""

    def __init__(self, feature_ids: tuple[str, ...] = (), *, bindings: Any = None) -> None:
        self.feature_ids = feature_ids
        self.bindings = bindings

    def fit(self, panel: pl.DataFrame, label_col: str = "label") -> _LimitDistanceModel:
        del panel, label_col
        return self

    def score(self, cross: pl.DataFrame) -> list[float]:
        return [-float(row["m30_limit_distance"]) for row in cross.iter_rows(named=True)]


def _frozen_market(scratch: Path) -> tuple[pl.DataFrame, pl.DataFrame, Path, Path]:
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), scratch, DAY, DAY, "30m"
    )
    assert minutes is not None
    stamp = dt.datetime(2024, 1, 2)

    def at(asset: str, moment: dt.datetime) -> pl.Expr:
        return (pl.col("asset") == asset) & (pl.col("date") == moment)

    minutes = minutes.with_columns(
        pl.when(at(ASSET_A, stamp.replace(hour=14, minute=30)))
        .then(pl.lit(A_1430))
        .when(at(ASSET_A, stamp.replace(hour=15, minute=0)))
        .then(pl.lit(A_FINAL))
        .when(at(ASSET_B, stamp.replace(hour=14, minute=30)))
        .then(pl.lit(B_1430))
        .when(at(ASSET_B, stamp.replace(hour=15, minute=0)))
        .then(pl.lit(B_FINAL))
        .otherwise(pl.col("close"))
        .alias("close")
    )
    return daily, minutes, calendar_path, stock_path


def _seed_forming_aggregator() -> MinuteBarAggregator:
    aggregator = MinuteBarAggregator()
    for asset, opening, forming in (
        (ASSET_A, 9.30, A_FORMING),
        (ASSET_B, 27.45, B_FORMING),
    ):
        aggregator.on_sample(
            asset,
            {"price": opening, "volume": 1_000_000.0, "amount": opening * 1_000_000.0},
            now=SLOT_1445,
        )
        aggregator.on_sample(
            asset,
            {"price": forming, "volume": 1_200_000.0, "amount": forming * 1_200_000.0},
            now=SLOT_1457,
        )
    return aggregator


def _manager(tmp_path: Path, tracking: TrackingStore, clock: _Clock) -> StrategyRuntimeManager:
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
    manager._state_file = lambda: tmp_path / "strategy_runtimes.json"
    return manager


def _record_pass(principal: float = 1_000_000.0) -> tuple[str, dict[str, Any]]:
    """Record a real PASS fingerprint for the built-in identity, no market replay."""
    effective = canonical_backtest_config(LightGBM30mStrategy, dict(CONFIG), initial_cash=principal)
    frames = SimpleNamespace(
        snapshot=SimpleNamespace(
            window_start=DAY,
            end=DAY,
            digest="local-30m:ac6001-paper-admission",
        )
    )
    cutoffs = (dt.datetime(2024, 1, 2, 10, 30),)
    scope = scope_for_local(LightGBM30mStrategy, effective, frames, preset_id=None, cutoffs=cutoffs)
    fingerprint = scope_fingerprint(
        __import__(
            "quantide.service.strategy_gate", fromlist=["declaration_for_config"]
        ).declaration_for_config(LightGBM30mStrategy, effective),
        scope,
    )
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-ac6001-paper-admission",
            strategy_id="LightGBM30mStrategy",
            preset_id=None,
            start=DAY.isoformat(),
            end=DAY.isoformat(),
            fingerprint=fingerprint,
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at=dt.datetime(2026, 12, 4, tzinfo=dt.UTC).isoformat(),
            data_hash="local-30m:ac6001-paper-admission",
        )
    )
    snapshot = {
        "fingerprint": fingerprint,
        "strategy_id": "LightGBM30mStrategy",
        "preset_id": None,
        "start": DAY.isoformat(),
        "end": DAY.isoformat(),
        "data_hash": "local-30m:ac6001-paper-admission",
        "cutoffs": [cutoffs[0].isoformat()],
    }
    return fingerprint, snapshot


def _start_runtime(
    manager: StrategyRuntimeManager,
    handle: Any,
    fingerprint: str,
    snapshot: dict[str, Any],
) -> Any:
    return manager._start_verified_runtime(
        mode="paper",
        strategy_name="LightGBM30mStrategy",
        config=dict(CONFIG),
        broker=handle,
        portfolio_id=PORTFOLIO_ID,
        source_backtest_portfolio_id="bt-ac6001-paper",
        account_kind=BrokerKind.SIMULATION.value,
        interval="30m",
        market_data=SimpleNamespace(),
        principal=1_000_000.0,
        runtime_id=RUNTIME_ID,
        strategy_id="s1",
        persist=False,
        gate_meta={"gate_fingerprint": fingerprint, "gate_snapshot": snapshot},
    )


class _NoThread:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        pass


def _build_handle(clock: _Clock, tmp_path: Path) -> tuple[PaperBroker, Any]:
    paper = PaperBroker(
        portfolio_id=PORTFOLIO_ID,
        principal=1_000_000,
        slippage=0.0,
        market_data=_MarketData(clock),
        clock=clock,
    )
    paper._bar_view._minute_aggregator = _seed_forming_aggregator()
    handle = PortBackedBroker(
        port=paper,
        portfolio_id=PORTFOLIO_ID,
        kind=BrokerKind.SIMULATION,
        portfolio_name=PORTFOLIO_ID,
        status=True,
        is_connected=True,
    )
    return paper, handle


def _run_paper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock_now: dt.datetime | None,
    before_tick: Any | None = None,
) -> dict[str, Any]:
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)
    monkeypatch.setattr(
        "quantide.strategies.example.lightgbm_30m.MinuteRankModel", _LimitDistanceModel
    )
    loaded = {"LightGBM30mStrategy": LightGBM30mStrategy}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr("quantide.service.strategy_runtime.threading.Thread", _NoThread)
    attached: list[Any] = []
    monkeypatch.setattr("quantide.service.strategy_runtime._attach_runtime_tasks", attached.append)

    previous_db_path = db.db_path
    paper: PaperBroker | None = None
    captured: dict[str, Any] = {"attached": attached}
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "paper.db")
        tracking = TrackingStore(tmp_path / "tracking.db")
        clock = _Clock(clock_now or SLOT_1457)
        manager = _manager(tmp_path, tracking, clock)
        fingerprint, snapshot = _record_pass()
        try:
            paper, handle = _build_handle(clock, tmp_path)
            runtime = _start_runtime(manager, handle, fingerprint, snapshot)
            captured["runtime"] = runtime
            captured["plan"] = runtime.execution_plan
            captured["scheduler_plan"] = _attach_execution_plan(runtime)

            session = manager._prepare_session(runtime, "30m")
            strategy = session.strategy
            strategy.pool = (ASSET_A, ASSET_B)
            strategy._last_retrain_slot = SLOT_1500
            captured["strategy"] = strategy
            captured["session"] = session
            captured["clock"] = clock
            captured["paper"] = paper

            if before_tick is not None:
                before_tick(session, clock)

            asyncio.run(session.tick(clock.now()))
            captured["decision"] = dict(strategy._decision or {})
            captured["orders"] = db.orders_all(PORTFOLIO_ID)
            captured["trades"] = db.trades_all(PORTFOLIO_ID)
            paper.on_quote({ASSET_A: {"lastPrice": A_FORMING, "volume": 1_000_000}})
            captured["trades_after_quote"] = db.trades_all(PORTFOLIO_ID)
            clock.set_now(SLOT_1500)
            asyncio.run(session.tick(SLOT_1500))
            captured["orders_after_close"] = db.orders_all(PORTFOLIO_ID)
            captured["trades_after_close"] = db.trades_all(PORTFOLIO_ID)
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)
    return captured


def test_paper_runtime_threads_one_trusted_plan_to_constructor_and_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _run_paper(tmp_path, monkeypatch, clock_now=SLOT_1457)
    plan = captured["plan"]
    strategy = captured["strategy"]

    assert plan is not None
    assert plan.mode == "cheat_on_close"
    assert plan.decision_time == (14, 57)
    assert plan.lead_minutes == 3
    # The same object reaches the constructor and the scheduler helper.
    assert strategy.execution is plan
    assert captured["scheduler_plan"] is plan
    assert captured["runtime"] in captured["attached"]


def test_paper_forming_bucket_decides_and_submits_at_1457(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _run_paper(tmp_path, monkeypatch, clock_now=SLOT_1457)
    decision = captured["decision"]

    assert decision["slot"] == SLOT_1500.isoformat()
    assert decision["planned_time"] == SLOT_1457.isoformat()
    assert decision["callback_time"] == SLOT_1457.isoformat()
    assert decision["data_source"] == "forming"
    assert decision["data_cutoff"] == SLOT_1457.isoformat()
    assert decision["status"] == "ready"
    assert decision["targets"] == [ASSET_A]

    orders = captured["orders"]
    assert orders.height == 1
    order = orders.row(0, named=True)
    assert order["asset"] == ASSET_A
    assert order["tm"].replace(tzinfo=None) == SLOT_1457

    # The order fills only against the real forming quote, never the 15:00 close.
    assert captured["trades"].is_empty()
    trades = captured["trades_after_quote"]
    assert trades.height == 1
    trade = trades.row(0, named=True)
    assert trade["asset"] == ASSET_A
    assert trade["price"] == pytest.approx(A_FORMING)
    assert trade["price"] != pytest.approx(A_FINAL)
    assert trade["tm"].replace(tzinfo=None) == SLOT_1457

    # The ordinary 15:00 closed tick neither replays nor resubmits.
    assert captured["orders_after_close"].height == 1
    assert captured["trades_after_close"].height == 1


def test_paper_missing_trusted_clock_refuses_the_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing clock is a proven non-submission, not a silent freeze.

    The close-window guard refuses at the delegation boundary, so the durable
    claim is concluded as ``completed`` with the miss reason and no order is
    sent.  The strategy's own published decision must not survive as success.
    """

    def _drop_clock(session: Any, clock: _Clock) -> None:
        session._clock = None
        session.manager._runtime = SimpleNamespace(clock=None)

    captured = _run_paper(tmp_path, monkeypatch, clock_now=SLOT_1457, before_tick=_drop_clock)
    runtime = captured["runtime"]

    assert captured["orders"].is_empty()
    assert captured["trades_after_quote"].is_empty()
    claim = captured["session"].manager.tracking_store.get_close_window_claim(
        runtime.runtime_id, DAY.isoformat()
    )
    assert claim is not None
    assert claim["status"] == "completed"
    assert "交易时钟缺失" in str(claim.get("detail") or "")
    assert runtime.status == "running"


def test_paper_submission_after_the_close_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _run_paper(tmp_path, monkeypatch, clock_now=SLOT_1500)
    decision = captured["decision"]

    # At/after the close there is no forming decision and no order.
    assert decision.get("status") != "ready"
    assert captured["orders"].is_empty()
    assert captured["trades_after_quote"].is_empty()


def test_paper_entry_refuses_a_subclass_and_keeps_public_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Subclass(LightGBM30mStrategy):
        pass

    assert paper_execution_gap(_Subclass, dict(CONFIG)) is not None
    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_paper_execution(dict(CONFIG), _Subclass, "30m")
    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_execution(dict(CONFIG), LightGBM30mStrategy)

    loaded = {"LightGBM30mStrategy": _Subclass}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )
    from quantide.service.paper_admission import trusted_runtime_plan

    assert trusted_runtime_plan("paper", "LightGBM30mStrategy", dict(CONFIG), "30m") is None


def test_paper_entry_never_admits_live_or_out_of_range_lead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = {"LightGBM30mStrategy": LightGBM30mStrategy}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )
    from quantide.service.paper_admission import trusted_runtime_plan

    assert trusted_runtime_plan("live", "LightGBM30mStrategy", dict(CONFIG), "30m") is None
    for lead in (0, 30, 31, -1):
        config = {**CONFIG, "cheat_on_close_lead_minutes": lead}
        with pytest.raises(ValueError, match="1..29"):
            resolve_paper_execution(config, LightGBM30mStrategy, "30m")
        assert paper_execution_gap(LightGBM30mStrategy, config) is not None


def test_next_open_paper_plan_is_unchanged() -> None:
    config = {**CONFIG, "fill_mode": "next_open"}
    config.pop("cheat_on_close_lead_minutes", None)
    plan = resolve_paper_execution(config, LightGBM30mStrategy, "30m")
    assert plan.mode == "next_open"
    assert plan.queued is True
    assert plan.decision_time == (9, 30)


def test_ce_live_gate_is_unchanged() -> None:
    from quantide.config.features import FeatureUnavailableError, require_live_trading

    with pytest.raises(FeatureUnavailableError):
        require_live_trading()


def test_paper_deploy_requires_a_finished_backtest(tmp_path: Path) -> None:
    manager = _manager(tmp_path, TrackingStore(tmp_path / "t.db"), _Clock(SLOT_1457))
    run = BacktestRun(
        runtime_id="backtest:bt",
        portfolio_id="bt",
        strategy_name="LightGBM30mStrategy",
        config=dict(CONFIG),
        interval="30m",
        start_date=DAY.isoformat(),
        end_date=DAY.isoformat(),
        initial_cash=1_000_000.0,
        status="failed",
    )
    manager._backtest_history["bt"] = run
    with pytest.raises(RuntimeError):
        manager.deploy_to_paper("bt", 1_000_000.0, manager._registry, manager._market_data)


def test_paper_deploy_gate_accepts_the_builtin_plan() -> None:
    """The deploy gate no longer refuses the exact built-in 30m close plan."""
    for lead in (1, 3, 29):
        assert (
            paper_execution_gap(
                LightGBM30mStrategy, {**CONFIG, "cheat_on_close_lead_minutes": lead}
            )
            is None
        )


def test_paper_deploy_gate_still_refuses_a_same_named_impostor() -> None:
    impostor = type(
        "LightGBM30mStrategy",
        (BaseStrategy,),
        {"BAR_INTERVAL": "30m", "__module__": "quantide.strategies.example.lightgbm_30m"},
    )
    gap = paper_execution_gap(impostor, dict(CONFIG))
    assert gap is not None
    assert UNSUPPORTED in gap


def test_simulation_gate_error_type_is_preserved() -> None:
    # The deploy gate raises SimulationGateError, not a bare ValueError.
    assert issubclass(SimulationGateError, RuntimeError)


def test_restart_entry_restores_the_same_trusted_paper_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restarted paper runtime re-verifies the gate and reuses the trusted plan.

    This drives the real restore entry (``start_strategy_runtime`` →
    ``_prepare_runtime_start`` → ``_start_from_spec`` → ``_start_verified_runtime``)
    rather than the direct start helper.  The persisted spec carries the real
    PASS fingerprint, so no market replay is needed, and the restored runtime
    must hold the same 14:57 close plan for construction and scheduling.
    """
    loaded = {"LightGBM30mStrategy": LightGBM30mStrategy}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr("quantide.service.strategy_runtime.threading.Thread", _NoThread)
    attached: list[Any] = []
    monkeypatch.setattr("quantide.service.strategy_runtime._attach_runtime_tasks", attached.append)
    monkeypatch.setattr(
        "quantide.service.strategy_gate.read_market_for",
        lambda *_a, **_k: pytest.fail("restart must not replay the market"),
    )

    previous_db_path = db.db_path
    db.init(tmp_path / "restart.db")
    try:
        tracking = TrackingStore(tmp_path / "tracking.db")
        clock = _Clock(SLOT_1457)
        manager = _manager(tmp_path, tracking, clock)
        fingerprint, snapshot = _record_pass()
        handle = SimpleNamespace(cash=1_000_000.0, positions={}, avail=0)
        spec = {
            "runtime_id": RUNTIME_ID,
            "mode": "paper",
            "strategy_name": "LightGBM30mStrategy",
            "strategy_id": "s1",
            "portfolio_id": PORTFOLIO_ID,
            "source_backtest_portfolio_id": "bt-ac6001-paper",
            "account_kind": BrokerKind.SIMULATION.value,
            "status": "running",
            "config": dict(CONFIG),
            "principal": 1_000_000.0,
            "interval": "30m",
            "gate_fingerprint": fingerprint,
            "gate_snapshot": snapshot,
        }
        manager._runtime_specs[RUNTIME_ID] = spec
        manager._registry = SimpleNamespace(
            get=lambda kind, portfolio_id: handle if portfolio_id == PORTFOLIO_ID else None
        )
        manager._market_data = SimpleNamespace()

        runtime = manager.start_strategy_runtime(RUNTIME_ID)

        assert runtime.execution_plan is not None
        assert runtime.execution_plan.mode == "cheat_on_close"
        assert runtime.execution_plan.decision_time == (14, 57)
        assert _attach_execution_plan(runtime) is runtime.execution_plan
        assert runtime in attached
    finally:
        db.close()
        if previous_db_path:
            db.init(previous_db_path)
