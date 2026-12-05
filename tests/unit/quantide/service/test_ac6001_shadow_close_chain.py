"""AC-6001 shadow slice: replay the closed 15:00 bucket once with the final close.

The frozen market is the same one used by the backtest and paper chain tests:

* ``000001.SZ`` 14:30 = 9.20, forming 14:57 = 9.35, final 15:00 = 9.30;
* ``600036.SH`` 14:30 = 27.55, forming 14:57 = 27.40, final 15:00 = 27.60.

The deterministic model scores ``-m30_limit_distance``.  The paper instance
decides at 14:57 from the forming bucket and targets ``000001.SZ``; the shadow
historical replay may only run after 15:00 and reads the final close, which
targets ``600036.SH``.  Both signals persist independently under
``source="actual"`` and ``source="shadow"``.

The slice drives the real ``IntradayShadowRunner`` / ``ShadowBroker`` / strategy
decision / disk ``TrackingStore``.  The paper side is driven through the real
``StrategySession`` so its 14:57 signal, target and cutoff are produced by the
same code the accepted paper slice uses.  No replay step or order success is
mocked; test-only injection is limited to the frozen market, the controlled
execution plan, the deterministic model and the strategy loader.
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
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service import backtest_options
from quantide.service.backtest_options import ExecutionPlan
from quantide.service.minute_bar_aggregator import MinuteBarAggregator
from quantide.service.shadow_intraday import (
    IntradayShadowRunner,
    latest_closed_session_slot,
)
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import ACTUAL, READY, SHADOW, store_for
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
DAY = dt.date(2024, 1, 2)
DAY2 = dt.date(2024, 1, 3)
SLOT_1000 = dt.datetime(2024, 1, 2, 10, 0)
SLOT_1430 = dt.datetime(2024, 1, 2, 14, 30)
SLOT_1445 = dt.datetime(2024, 1, 2, 14, 45)
SLOT_1457 = dt.datetime(2024, 1, 2, 14, 57)
SLOT_1500 = dt.datetime(2024, 1, 2, 15, 0)

A_1430, A_FORMING, A_FINAL = 9.20, 9.35, 9.30
B_1430, B_FORMING, B_FINAL = 27.55, 27.40, 27.60
UP_A, DOWN_A = 10.33, 8.45
UP_B, DOWN_B = 30.60, 25.04

PLAN = ExecutionPlan(
    mode="cheat_on_close",
    variant="cheat_on_close",
    queued=False,
    decision_time=(14, 57),
    explicit=True,
    lead_minutes=3,
)
POOL = [ASSET_A, ASSET_B, *[f"{index:06d}.SZ" for index in range(100, 118)]]
CONFIG: dict[str, Any] = {
    "pool": POOL,
    "features": list(MINUTE_FACTOR_IDS),
    "top_k": 1,
    "retrain_bars": 1000,
    "slippage": 0.0,
}
PORTFOLIO_ID = "ac6001-shadow-close-chain"
RUNTIME_ID = "paper:" + PORTFOLIO_ID
STRATEGY_NAME = "ShadowOracle30m"


class _Clock:
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now

    def set_now(self, moment: dt.datetime) -> None:
        self._now = moment


class _MarketData:
    """Boundary quote/limit port for the paper instance."""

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

    def score(self, cross: pl.DataFrame) -> list[float]:
        return [-float(row["m30_limit_distance"]) for row in cross.iter_rows(named=True)]


class _OracleStrategy(LightGBM30mStrategy):
    """Real strategy with the controlled plan and deterministic model injected."""

    calls: list[tuple[bool, dt.datetime]] = []

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, config, model=_LimitDistanceModel(), execution=PLAN)
        self._last_retrain_slot = SLOT_1500
        self.pool = (ASSET_A, ASSET_B)

    async def on_bar(self, tm: dt.datetime) -> None:
        type(self).calls.append((bool(self.config.get("_shadow_mode")), tm))
        await super().on_bar(tm)


def _frozen_market(scratch: Path) -> tuple[pl.DataFrame, pl.DataFrame, Path, Path]:
    """Two sessions of the real offline sample; day-one tail buckets are pinned."""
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


def _paper_session(
    tracking: TrackingStore, handle: Any, strategy: Any, clock: _Clock
) -> StrategySession:
    runtime = SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id=PORTFOLIO_ID,
        strategy_id="s1",
        config={"cheat_on_close_lead_minutes": 3},
        broker=handle,
    )

    async def _no_intents(_runtime_id: str, _now: dt.datetime) -> int:
        return 0

    manager = SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime=SimpleNamespace(clock=clock),
        _runtime_specs={RUNTIME_ID: {}},
        _latest_completed_30m_bar=StrategyRuntimeManager._latest_completed_30m_bar,
        process_next_open_30m_intents=_no_intents,
        _save_specs=lambda: None,
        _sync_strategy_data_alarm=lambda *_args, **_kwargs: None,
    )
    return StrategySession(
        manager,
        runtime,
        strategy,
        [],
        handle,
        "30m",
        "cheat_on_close",
        (None, None),
        clock=clock,
    )


def _shadow_runtime() -> SimpleNamespace:
    return SimpleNamespace(
        runtime_id=RUNTIME_ID,
        portfolio_id=PORTFOLIO_ID,
        strategy_name=STRATEGY_NAME,
        strategy_id="s1",
        mode="paper",
        status="running",
        interval="30m",
        symbols=[ASSET_A, ASSET_B],
        config=dict(CONFIG),
        principal=1_000_000.0,
        broker=None,
    )


def _signal(path: Path, source: str):
    return store_for(path).get(
        RUNTIME_ID, source=source, slot=bar_slot_text(SLOT_1500), bar_interval="30m"
    )


@pytest.fixture
def controlled_plan(monkeypatch) -> Any:
    """Resolve the controlled plan only for the test strategy class."""
    import quantide.service.discovery as discovery

    class _Loader:
        @staticmethod
        def load_from_cache() -> dict[str, type[Any]]:
            return {STRATEGY_NAME: _OracleStrategy}

    monkeypatch.setattr(discovery, "strategy_loader", _Loader())
    original = backtest_options.resolve_execution

    def patched(config: dict[str, Any] | None, strategy_cls: type[Any] | None = None):
        if strategy_cls is _OracleStrategy:
            return PLAN
        return original(config, strategy_cls)

    monkeypatch.setattr(backtest_options, "resolve_execution", patched)
    return original


def test_shadow_replays_only_the_closed_1500_bucket_and_preserves_the_actual_side(
    tmp_path: Path, controlled_plan
) -> None:
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)
    frozen_limits = {
        row["asset"]: (row["down_limit"], row["up_limit"])
        for row in daily.filter(
            (pl.col("date") == DAY) & pl.col("asset").is_in([ASSET_A, ASSET_B])
        ).iter_rows(named=True)
    }
    assert frozen_limits == {ASSET_A: (DOWN_A, UP_A), ASSET_B: (DOWN_B, UP_B)}

    # The production 30m cheat_on_close guard stays in place for every class
    # except the controlled test strategy.
    with pytest.raises(ValueError, match="30 分钟策略暂不支持"):
        controlled_plan({"fill_mode": "cheat_on_close"}, LightGBM30mStrategy)

    _OracleStrategy.calls = []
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
        try:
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
            paper_strategy = _OracleStrategy(handle, dict(CONFIG))
            paper_session = _paper_session(tracking, handle, paper_strategy, clock)

            # ---- paper side: forming decision at 14:57, real fill at 9.35 ----
            asyncio.run(paper_session.tick(SLOT_1457))
            paper.on_quote({ASSET_A: {"lastPrice": A_FORMING, "volume": 1_000_000}})
            actual = _signal(tracking.path, ACTUAL)
            assert actual is not None
            assert actual.status == READY
            assert actual.targets == (ASSET_A,)
            assert actual.data_cutoff == SLOT_1457.isoformat()
            assert actual.signal_date == DAY.isoformat()

            # ---- 14:57: only the already-closed 14:30 bucket may replay ------
            assert latest_closed_session_slot(SLOT_1457) == SLOT_1430
            runner = IntradayShadowRunner(tracking)
            assert runner.run(_shadow_runtime(), SLOT_1457) == 1
            run = tracking.get_run(RUNTIME_ID)
            assert run is not None
            assert run["last_tracking_slot"] == bar_slot_text(SLOT_1430)
            assert tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run") is None
            assert _signal(tracking.path, SHADOW) is None

            # ---- paper side closes the session at 15:00 without resending ----
            clock.set_now(SLOT_1500)
            asyncio.run(paper_session.tick(SLOT_1500))
            actual_after_paper = _signal(tracking.path, ACTUAL)
            assert actual_after_paper == actual
            actual_bar = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="actual")
            assert actual_bar is not None
            assert [position["asset"] for position in actual_bar["positions"]] == [ASSET_A]
            assert db.orders_all(PORTFOLIO_ID).height == 1
            assert db.trades_all(PORTFOLIO_ID).height == 1

            # ---- 15:00: the real closed bucket replays exactly once ----------
            assert latest_closed_session_slot(SLOT_1500) == SLOT_1500
            assert runner.run(_shadow_runtime(), SLOT_1500) == 1
            dry = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run")
            assert dry is not None
            assert dry["bar_slot"] == bar_slot_text(SLOT_1500)
            assert dry["trades"]
            trade = dry["trades"][0]
            assert trade["asset"] == ASSET_B
            assert trade["price"] == pytest.approx(B_FINAL)
            assert trade["price"] != pytest.approx(B_FORMING)
            assert dry["cash"] < 1_000_000.0
            assert [position["asset"] for position in dry["positions"]] == [ASSET_B]
            shadow = _signal(tracking.path, SHADOW)
            assert shadow is not None
            assert shadow.status == READY
            assert shadow.targets == (ASSET_B,)
            assert shadow.data_cutoff == SLOT_1500.isoformat()
            # Same 15:00 slot, independent instances: the paper row keeps its
            # forming target/timing while the shadow row carries the final one.
            assert actual.source == ACTUAL
            assert shadow.source == SHADOW
            assert actual.slot == shadow.slot == bar_slot_text(SLOT_1500)

            # The historical replay did not overwrite the paper decision or
            # the actual account snapshot for the same 15:00 slot.
            assert _signal(tracking.path, ACTUAL) == actual
            assert _signal(tracking.path, ACTUAL).targets == (ASSET_A,)
            preserved = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="actual")
            assert preserved == actual_bar
            assert [position["asset"] for position in preserved["positions"]] == [ASSET_A]

            # ---- repeated tick and restart must not fill again --------------
            assert runner.run(_shadow_runtime(), SLOT_1500) == 0
            restarted = IntradayShadowRunner(tracking)
            assert restarted.run(_shadow_runtime(), SLOT_1500) == 0
            after = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run")
            assert after == dry
            assert len(after["trades"]) == 1
            assert _signal(tracking.path, SHADOW) == shadow
            assert _signal(tracking.path, ACTUAL) == actual

            # The shadow only ever saw the final slot on or after 15:00; the
            # 14:57 paper call and the 14:30 replay are clearly distinct.
            assert _OracleStrategy.calls == [
                (False, SLOT_1457),
                (True, SLOT_1430),
                (True, SLOT_1500),
            ]
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)


class _WithoutFinalBucket:
    """Real minute model with the day-one 15:00 rows withheld."""

    def __init__(self, model: Any) -> None:
        self._model = model

    def _without_final(self, frame: Any) -> Any:
        if not isinstance(frame, pl.DataFrame):
            return frame
        return frame.filter(pl.col("date") != SLOT_1500)

    def get_bars(self, *args: Any, **kwargs: Any) -> Any:
        return self._without_final(self._model.get_bars(*args, **kwargs))

    def get_bars_in_range(self, *args: Any, **kwargs: Any) -> Any:
        return self._without_final(self._model.get_bars_in_range(*args, **kwargs))


def test_missing_final_bucket_is_a_gap_not_a_1430_or_forming_substitute(
    tmp_path: Path, controlled_plan
) -> None:
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)

    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        from quantide.data.models.minute_bars import minute_bars

        tracking = TrackingStore(tmp_path / "missing-final.db")
        tracking.ensure_run(
            RUNTIME_ID,
            PORTFOLIO_ID,
            start_date=DAY,
            fill_timing="cheat_on_close",
            bar_interval="30m",
            start_slot=bar_slot_text(SLOT_1430),
        )
        runner = IntradayShadowRunner(tracking, minute_model=_WithoutFinalBucket(minute_bars))

        assert runner.run(_shadow_runtime(), SLOT_1457) == 1
        run = tracking.get_run(RUNTIME_ID)
        assert run is not None
        assert run["last_tracking_slot"] == bar_slot_text(SLOT_1430)

        # The final bucket is absent: the runner records the gap and stops.
        assert runner.run(_shadow_runtime(), SLOT_1500) == 0
        run = tracking.get_run(RUNTIME_ID)
        assert run is not None
        assert run["last_tracking_slot"] == bar_slot_text(SLOT_1430)
        assert run["gap_slots"] == [bar_slot_text(SLOT_1500)]
        assert tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1500), source="dry_run") is None
        assert _signal(tracking.path, SHADOW) is None
        # 14:30 is a real, separately replayed closed slot; it is not promoted
        # to the 15:00 decision and it carries no order.
        early = tracking.get_bar(RUNTIME_ID, bar_slot_text(SLOT_1430), source="dry_run")
        assert early is not None
        assert early["trades"] == []
