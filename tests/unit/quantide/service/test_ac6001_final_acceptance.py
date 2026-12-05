"""AC-6001 final acceptance: real shadow entry plus next-open boundary proof.

Two independent checks on the same frozen two-asset fixture:

1. **Shadow entry with the real built-in class.**  No controlled plan and no
   resolver patch: the runtime's plan is resolved by the trusted paper entry,
   and the real ``LightGBM30mStrategy`` is constructed by the shadow builder.
   The frozen forming/final prices rank the two assets in *opposite* order, so a
   forming read and a final-close read are visibly different.  The paper instance
   decides at 14:57 from the forming bucket; the shadow may only replay the
   closed 15:00 bucket after the close, reads the final close, and persists its
   own signal without overwriting or double-replaying the paper decision.

2. **next_open uses the closed signal and submits at the next tradable open.**
   The real strategy decides on the closed bar, the durable 30m proxy records
   the next eligible bar, and no order exists until that boundary is drained.
   The lunch break (11:30 → 13:00) and the overnight gap (15:00 → next session
   09:30) are both exercised through the real intent processor.

Only the deterministic model, the frozen offline market, the trading clock and
the aggregator samples are injected.  ``resolve_execution`` is never patched.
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
from quantide.data.datasets.wind_tunnel import Status
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service.backtest_options import resolve_execution
from quantide.service.minute_bar_aggregator import MinuteBarAggregator
from quantide.service.shadow_intraday import (
    IntradayShadowRunner,
    latest_closed_session_slot,
)
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_gate import (
    canonical_backtest_config,
    declaration_for_config,
    scope_for_local,
)
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.service.strategy_reports import record_report
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_signals import ACTUAL, READY, SHADOW, store_for
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text
from quantide.service.strategy_wind_tunnel import (
    StrategyCheck,
    StrategyWindTunnelReport,
    scope_fingerprint,
)
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
DAY = dt.date(2024, 1, 2)
DAY2 = dt.date(2024, 1, 3)
SLOT_1000 = dt.datetime(2024, 1, 2, 10, 0)
SLOT_1130 = dt.datetime(2024, 1, 2, 11, 30)
SLOT_1300 = dt.datetime(2024, 1, 2, 13, 0)
SLOT_1430 = dt.datetime(2024, 1, 2, 14, 30)
SLOT_1445 = dt.datetime(2024, 1, 2, 14, 45)
SLOT_1457 = dt.datetime(2024, 1, 2, 14, 57)
SLOT_1500 = dt.datetime(2024, 1, 2, 15, 0)
NEXT_OPEN = dt.datetime(2024, 1, 3, 9, 30)

A_1430, A_FORMING, A_FINAL = 9.20, 9.35, 9.30
B_1430, B_FORMING, B_FINAL = 27.55, 27.40, 27.60
UP_A, DOWN_A = 10.33, 8.45
UP_B, DOWN_B = 30.60, 25.04

UNSUPPORTED = "30 分钟策略暂不支持收盘价成交（cheat_on_close），计划 v0.6"
POOL = [ASSET_A, ASSET_B, *[f"{index:06d}.SZ" for index in range(100, 118)]]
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
PORTFOLIO_ID = "ac6001-final"
RUNTIME_ID = "paper:" + PORTFOLIO_ID


class _Clock:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set_now(self, moment: dt.datetime) -> None:
        self._now = moment


class _MarketData:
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


class _InverseLimitDistanceModel:
    """Deterministic ranker; forming and final reads rank the assets oppositely."""

    def __init__(self, feature_ids: tuple[str, ...] = (), *, bindings: Any = None) -> None:
        self.feature_ids = feature_ids
        self.bindings = bindings

    def fit(self, panel: pl.DataFrame, label_col: str = "label") -> _InverseLimitDistanceModel:
        del panel, label_col
        return self

    def score(self, cross: pl.DataFrame) -> list[float]:
        return [-float(row["m30_limit_distance"]) for row in cross.iter_rows(named=True)]


def _frozen_market(scratch: Path) -> tuple[pl.DataFrame, pl.DataFrame, Path, Path]:
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), scratch, DAY, DAY2, "30m"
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


def _record_pass(
    config: dict[str, Any], principal: float = 1_000_000.0
) -> tuple[str, dict[str, Any]]:
    effective = canonical_backtest_config(LightGBM30mStrategy, dict(config), initial_cash=principal)
    frames = SimpleNamespace(
        snapshot=SimpleNamespace(
            window_start=DAY,
            end=DAY2,
            digest="local-30m:ac6001-final",
        )
    )
    cutoffs = (dt.datetime(2024, 1, 2, 10, 30),)
    scope = scope_for_local(LightGBM30mStrategy, effective, frames, preset_id=None, cutoffs=cutoffs)
    fingerprint = scope_fingerprint(declaration_for_config(LightGBM30mStrategy, effective), scope)
    record_report(
        StrategyWindTunnelReport(
            run_id="wt-ac6001-final",
            strategy_id="LightGBM30mStrategy",
            preset_id=None,
            start=DAY.isoformat(),
            end=DAY2.isoformat(),
            fingerprint=fingerprint,
            status=Status.PASS,
            checks=(StrategyCheck("S2.smoke", True, Status.PASS),),
            first_difference=None,
            generated_at=dt.datetime(2026, 12, 4, tzinfo=dt.UTC).isoformat(),
            data_hash="local-30m:ac6001-final",
        )
    )
    snapshot = {
        "fingerprint": fingerprint,
        "strategy_id": "LightGBM30mStrategy",
        "preset_id": None,
        "start": DAY.isoformat(),
        "end": DAY2.isoformat(),
        "data_hash": "local-30m:ac6001-final",
        "cutoffs": [cutoffs[0].isoformat()],
    }
    return fingerprint, snapshot


class _NoThread:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        pass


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


def _start_runtime(
    manager: StrategyRuntimeManager,
    handle: Any,
    config: dict[str, Any],
    fingerprint: str,
    snapshot: dict[str, Any],
) -> Any:
    return manager._start_verified_runtime(
        mode="paper",
        strategy_name="LightGBM30mStrategy",
        config=dict(config),
        broker=handle,
        portfolio_id=PORTFOLIO_ID,
        source_backtest_portfolio_id="bt-ac6001-final",
        account_kind=BrokerKind.SIMULATION.value,
        interval="30m",
        market_data=SimpleNamespace(),
        principal=1_000_000.0,
        runtime_id=RUNTIME_ID,
        strategy_id="s1",
        persist=False,
        gate_meta={"gate_fingerprint": fingerprint, "gate_snapshot": snapshot},
    )


def _build_handle(clock: _Clock) -> tuple[PaperBroker, Any]:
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


def _patch_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "quantide.strategies.example.lightgbm_30m.MinuteRankModel", _InverseLimitDistanceModel
    )
    loaded = {"LightGBM30mStrategy": LightGBM30mStrategy}
    monkeypatch.setattr(
        "quantide.service.strategy_runtime.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr(
        "quantide.service.discovery.strategy_loader.load_from_cache", lambda: loaded
    )
    monkeypatch.setattr("quantide.service.strategy_runtime.threading.Thread", _NoThread)
    monkeypatch.setattr(
        "quantide.service.strategy_runtime._attach_runtime_tasks", lambda _runtime: None
    )


def _signal(path: Path, source: str):
    return store_for(path).get(
        RUNTIME_ID, source=source, slot=bar_slot_text(SLOT_1500), bar_interval="30m"
    )


def test_real_shadow_entry_replays_the_final_close_once_without_touching_paper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)
    _patch_runtime(monkeypatch)
    # The trusted paper entry is the only thing that resolves this plan.
    with pytest.raises(ValueError, match=UNSUPPORTED):
        resolve_execution(dict(CLOSE_CONFIG), LightGBM30mStrategy)

    previous_db_path = db.db_path
    paper: PaperBroker | None = None
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "paper.db")
        tracking = TrackingStore(tmp_path / "tracking.db")
        tracking.ensure_run(
            RUNTIME_ID,
            PORTFOLIO_ID,
            start_date=DAY,
            fill_timing="cheat_on_close",
            bar_interval="30m",
            start_slot=bar_slot_text(SLOT_1430),
        )
        clock = _Clock(SLOT_1457)
        manager = _manager(tmp_path, tracking, clock)
        fingerprint, snapshot = _record_pass(CLOSE_CONFIG)
        try:
            paper, handle = _build_handle(clock)
            runtime = _start_runtime(manager, handle, CLOSE_CONFIG, fingerprint, snapshot)
            assert runtime.execution_plan is not None
            assert runtime.execution_plan.mode == "cheat_on_close"

            session = manager._prepare_session(runtime, "30m")
            strategy = session.strategy
            assert type(strategy) is LightGBM30mStrategy
            assert strategy.execution is runtime.execution_plan
            strategy.pool = (ASSET_A, ASSET_B)
            strategy._model = _InverseLimitDistanceModel()
            strategy._last_retrain_slot = SLOT_1500

            runner = IntradayShadowRunner(tracking)
            runtime.status = "running"

            # ---- 14:57 paper: forming decision, order, real fill -------------
            asyncio.run(session.tick(SLOT_1457))
            assert strategy._decision["data_source"] == "forming"
            assert strategy._decision["targets"] == [ASSET_A]
            paper.on_quote({ASSET_A: {"lastPrice": A_FORMING, "volume": 1_000_000}})
            actual = _signal(tracking.path, ACTUAL)
            assert actual is not None and actual.targets == (ASSET_A,)
            assert actual.data_cutoff == SLOT_1457.isoformat()

            # The forming paper decision must not make the shadow read 15:00.
            assert latest_closed_session_slot(SLOT_1457) == SLOT_1430
            assert runner.run(runtime, SLOT_1457) == 1
            assert tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run") is None
            assert _signal(tracking.path, SHADOW) is None
            run = tracking.get_run(RUNTIME_ID)
            assert run is not None and run["last_tracking_slot"] == bar_slot_text(SLOT_1430)

            # ---- 15:00 paper close: snapshot only, no resend -----------------
            clock.set_now(SLOT_1500)
            asyncio.run(session.tick(SLOT_1500))
            assert _signal(tracking.path, ACTUAL) == actual
            actual_bar = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="actual")
            assert actual_bar is not None
            assert [p["asset"] for p in actual_bar["positions"]] == [ASSET_A]
            assert db.orders_all(PORTFOLIO_ID).height == 1
            assert db.trades_all(PORTFOLIO_ID).height == 1

            # ---- 15:00 shadow: one final-close replay, opposite target -------
            assert runner.run(runtime, SLOT_1500) == 1
            dry = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run")
            assert dry is not None and dry["trades"]
            assert dry["trades"][0]["asset"] == ASSET_B
            assert dry["trades"][0]["price"] == pytest.approx(B_FINAL)
            assert dry["trades"][0]["price"] != pytest.approx(B_FORMING)
            shadow = _signal(tracking.path, SHADOW)
            assert shadow is not None and shadow.status == READY
            assert shadow.targets == (ASSET_B,)
            assert shadow.data_cutoff == SLOT_1500.isoformat()

            # Separate sources, same slot: the paper row is untouched.
            assert actual.source == ACTUAL and shadow.source == SHADOW
            assert actual.slot == shadow.slot == bar_slot_text(SLOT_1500)
            assert _signal(tracking.path, ACTUAL) == actual
            assert _signal(tracking.path, ACTUAL).targets == (ASSET_A,)
            assert (
                tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="actual")
                == actual_bar
            )

            # ---- no second replay on tick or restart -------------------------
            assert runner.run(runtime, SLOT_1500) == 0
            restarted = IntradayShadowRunner(tracking)
            assert restarted.run(runtime, SLOT_1500) == 0
            after = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run")
            assert after == dry and len(after["trades"]) == 1
            assert _signal(tracking.path, SHADOW) == shadow
            assert _signal(tracking.path, ACTUAL) == actual
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)


def test_next_open_uses_the_closed_signal_and_waits_for_the_next_tradable_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)
    _patch_runtime(monkeypatch)

    previous_db_path = db.db_path
    paper: PaperBroker | None = None
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "paper.db")
        tracking = TrackingStore(tmp_path / "tracking.db")
        clock = _Clock(SLOT_1130)
        manager = _manager(tmp_path, tracking, clock)
        fingerprint, snapshot = _record_pass(NEXT_OPEN_CONFIG)
        try:
            paper, handle = _build_handle(clock)
            runtime = _start_runtime(manager, handle, NEXT_OPEN_CONFIG, fingerprint, snapshot)
            # next_open is not the trusted close plan; it keeps the public path.
            assert runtime.execution_plan is None

            session = manager._prepare_session(runtime, "30m")
            strategy = session.strategy
            assert session.queued is True
            strategy.pool = (ASSET_A, ASSET_B)
            strategy._model = _InverseLimitDistanceModel()
            strategy._last_retrain_slot = SLOT_1500

            # ---- 11:30 closed signal: decision only, no order yet ------------
            asyncio.run(session.tick(SLOT_1130))
            assert strategy._decision["data_cutoff"] == SLOT_1130.isoformat()
            assert strategy._decision["data_source"] == "final_close"
            assert db.orders_all(PORTFOLIO_ID).is_empty()
            rows = tracking.list_next_open_intents(runtime_id=RUNTIME_ID)
            assert len(rows) == 1
            assert rows[0]["signal_bar"] == SLOT_1130.isoformat(timespec="seconds")
            assert rows[0]["target_bar"] == SLOT_1300.isoformat(timespec="seconds")

            # ---- lunch boundary: drained at 13:00, not before ----------------
            assert asyncio.run(manager.process_next_open_30m_intents(RUNTIME_ID, SLOT_1130)) == 0
            assert db.orders_all(PORTFOLIO_ID).is_empty()
            clock.set_now(SLOT_1300)
            asyncio.run(session.tick(SLOT_1300))
            lunch_orders = db.orders_all(PORTFOLIO_ID)
            assert lunch_orders.height == 1
            assert lunch_orders.row(0, named=True)["tm"].replace(tzinfo=None) == SLOT_1300

            # ---- 15:00 closed signal: target is the next session's open ------
            clock.set_now(SLOT_1500)
            asyncio.run(session.tick(SLOT_1500))
            assert db.orders_all(PORTFOLIO_ID).height == 1
            rows = tracking.list_next_open_intents(runtime_id=RUNTIME_ID)
            assert len(rows) == 1
            assert rows[0]["signal_bar"] == SLOT_1500.isoformat(timespec="seconds")
            assert rows[0]["target_bar"] == NEXT_OPEN.isoformat(timespec="seconds")

            # Before 09:30 nothing is submitted; at 09:30 the real order lands.
            assert (
                asyncio.run(
                    manager.process_next_open_30m_intents(
                        RUNTIME_ID, NEXT_OPEN - dt.timedelta(minutes=5)
                    )
                )
                == 0
            )
            assert db.orders_all(PORTFOLIO_ID).height == 1
            clock.set_now(NEXT_OPEN)
            asyncio.run(session.tick(NEXT_OPEN))
            overnight_orders = db.orders_all(PORTFOLIO_ID)
            assert overnight_orders.height == 2
            latest = overnight_orders.sort("tm").row(-1, named=True)
            assert latest["tm"].replace(tzinfo=None) == NEXT_OPEN
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)
