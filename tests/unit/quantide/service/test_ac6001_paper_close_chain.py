"""AC-6001 paper chain: the forming bucket decides and fills at 14:57.

The frozen market is the same one used by the backtest chain test:

* ``000001.SZ`` 14:30 = 9.20, forming 14:57 = 9.35, final 15:00 = 9.30;
* ``600036.SH`` 14:30 = 27.55, forming 14:57 = 27.40, final 15:00 = 27.60.

The deterministic model scores ``-m30_limit_distance``.  At the frozen daily
limits (10.33 / 30.60) the forming snapshot ranks ``000001.SZ`` first while both
closed buckets (the 14:30 proxy and the 15:00 final) rank ``600036.SH`` first,
so a paper decision that read either closed bucket would be visibly different.

The slice drives the real production paper chain: ``StrategySession`` (close
window, durable claim, guard), ``LightGBM30mStrategy.on_bar`` / ``rebuild_panel``
/ ``_rebalance``, ``PaperBroker`` order entry and quote matching, and the real
``MinuteBarAggregator`` feeding the forming 15:00 bucket.  The strategy receives
the production handle (``PortBackedBroker``) exactly as the runtime manager
builds it.  Test-only injection is limited to the isolated execution plan, the
frozen offline market, the trading clock, the deterministic model, and the
aggregator samples; successful orders are never mocked.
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
from quantide.data.models.calendar import calendar
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service.backtest_options import ExecutionPlan
from quantide.service.minute_bar_aggregator import MinuteBarAggregator
from quantide.service.sim_broker import PaperBroker
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text
from quantide.strategies.example._ml_intraday import (
    build_minute_panel,
    rank_slot,
    standardize_panel,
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
#: Frozen daily limits from the offline sample; the forming row reads them too.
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
PORTFOLIO_ID = "ac6001-paper-close-chain"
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

    def score(self, cross: pl.DataFrame) -> list[float]:
        return [-float(row["m30_limit_distance"]) for row in cross.iter_rows(named=True)]


class _OracleStrategy(LightGBM30mStrategy):
    """Real strategy with the test plan and a deterministic model injected."""

    calls: list[dt.datetime] = []

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, config, model=_LimitDistanceModel(), execution=PLAN)
        # The model is already fitted; never retrain on this one-day sample.
        self._last_retrain_slot = SLOT_1500
        # The pool contract is enforced at construction (20-50 names); this
        # slice's frozen market only prices these two.
        self.pool = (ASSET_A, ASSET_B)

    async def on_bar(self, tm: dt.datetime) -> None:
        type(self).calls.append(tm)
        await super().on_bar(tm)


def _frozen_market(scratch: Path) -> tuple[pl.DataFrame, pl.DataFrame, Path, Path]:
    """One session of the real offline sample with the last two buckets pinned."""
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
    """Real aggregator with the 14:57 samples of the still-forming 15:00 bucket."""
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


def _session(manager: SimpleNamespace, runtime: Any, strategy: Any, broker: Any, clock: _Clock):
    return StrategySession(
        manager,
        runtime,
        strategy,
        [],
        broker,
        "30m",
        "cheat_on_close",
        (None, None),
        clock=clock,
    )


def _first_open(minutes: pl.DataFrame, asset: str) -> float:
    """Return the session's first 30m open, unchanged by the pinned closes."""
    row = minutes.filter((pl.col("asset") == asset) & (pl.col("date") == SLOT_1000))
    return float(row["open"][0])


def _panel_at(panel: pl.DataFrame, moment: dt.datetime) -> pl.DataFrame:
    return panel.filter(pl.col("date") == moment)


def _rank_closed(strategy: _OracleStrategy, moment: dt.datetime) -> list[str]:
    """Rank the stored closed buckets up to ``moment`` with the same real model."""
    bars = strategy.load_pool_bars(moment, include_forming_bar=False, data_bar=moment)
    panel = build_minute_panel(
        bars,
        pl.DataFrame(),
        feature_ids=strategy._minute_features,
        daily_features=(),
        execution_mode=strategy.execution.mode,
        calendar=calendar,
        adjusted_minutes=True,
    )
    panel = standardize_panel(
        panel,
        feature_ids=strategy._minute_features,
        daily_features=(),
    )
    return [row["asset"] for row in rank_slot(strategy._model, panel, moment)]


def test_paper_forms_the_1500_bucket_and_fills_at_1457_without_a_close_tick_replay(
    tmp_path: Path,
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
    assert frozen_limits == {
        ASSET_A: (DOWN_A, UP_A),
        ASSET_B: (DOWN_B, UP_B),
    }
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

            # The raw broker exposes a list; the production handle the strategy
            # receives exposes the dict the strategy iterates.  The earlier
            # probe's ``list/items`` failure came from handing the raw broker to
            # the strategy, not from a production interface boundary.
            assert isinstance(paper.positions, list)
            assert isinstance(handle.positions, dict)

            strategy = _OracleStrategy(handle, dict(CONFIG))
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
            session = _session(manager, runtime, strategy, handle, clock)

            # ---- 14:57: the forming bucket decides and submits --------------
            asyncio.run(session.tick(SLOT_1457))

            assert _OracleStrategy.calls == [SLOT_1457]
            decision = strategy._decision
            assert decision is not None
            assert decision["slot"] == SLOT_1500.isoformat()
            assert decision["planned_time"] == SLOT_1457.isoformat()
            assert decision["callback_time"] == SLOT_1457.isoformat()
            assert decision["data_source"] == "forming"
            assert decision["data_cutoff"] == SLOT_1457.isoformat()
            assert decision["order_time"] == SLOT_1457.isoformat()
            assert decision["status"] == "ready"
            assert decision["targets"] == [ASSET_A]
            assert [row["asset"] for row in decision["candidates"]] == [ASSET_A, ASSET_B]

            # The panel read the forming 15:00 values, not the 14:30 proxy and
            # not the stored 15:00 final close.
            panel = strategy._panel
            assert panel is not None
            forming_rows = _panel_at(panel, SLOT_1500)
            assert forming_rows.height == 2
            early_rows = _panel_at(panel, SLOT_1430)
            assert early_rows.height == 2
            for asset, forming_close, early_close, final_close, up_limit in (
                (ASSET_A, A_FORMING, A_1430, A_FINAL, UP_A),
                (ASSET_B, B_FORMING, B_1430, B_FINAL, UP_B),
            ):
                base = _first_open(minutes, asset)
                forming_feature = forming_close / base - 1.0
                early_feature = early_close / base - 1.0
                final_feature = final_close / base - 1.0
                value = forming_rows.filter(pl.col("asset") == asset)["m30_open_return"][0]
                assert value == pytest.approx(forming_feature)
                assert value != pytest.approx(final_feature)
                distance = forming_rows.filter(pl.col("asset") == asset)["m30_limit_distance"][0]
                assert distance == pytest.approx(up_limit / forming_close - 1.0)
                early_value = early_rows.filter(pl.col("asset") == asset)["m30_open_return"][0]
                assert early_value == pytest.approx(early_feature)
                assert early_value != pytest.approx(forming_feature)

            # ---- one real order at the actual 14:57 submission instant ------
            orders = db.orders_all(PORTFOLIO_ID)
            assert orders.height == 1
            order = orders.row(0, named=True)
            assert order["asset"] == ASSET_A
            assert order["tm"].replace(tzinfo=None) == SLOT_1457
            assert order["price"] == 0.0

            # The decision's durable claim concluded before any fill: the order
            # is visible as an attempt, but no trade exists until a real quote
            # is delivered through the matcher.
            claim = tracking.get_close_window_claim(RUNTIME_ID, DAY.isoformat())
            assert claim is not None
            assert claim["status"] == "completed"
            assert claim["order_attempted"] is True
            assert claim["slot"] == bar_slot_text(SLOT_1500)
            assert db.trades_all(PORTFOLIO_ID).is_empty()
            assert session.close_day == DAY

            # ---- the 14:57 quote matches the order through real on_quote ----
            paper.on_quote({ASSET_A: {"lastPrice": A_FORMING, "volume": 1_000_000}})

            trades = db.trades_all(PORTFOLIO_ID)
            assert trades.height == 1
            trade = trades.row(0, named=True)
            assert trade["asset"] == ASSET_A
            assert trade["price"] == pytest.approx(A_FORMING)
            assert trade["price"] != pytest.approx(A_FINAL)
            assert trade["tm"].replace(tzinfo=None) == SLOT_1457
            assert trade["shares"] == pytest.approx(order["shares"])
            assert float(order["shares"]) > 0

            # ---- the ordinary 15:00 closed tick must not replay the decision -
            clock.set_now(SLOT_1500)
            asyncio.run(session.tick(SLOT_1500))

            assert _OracleStrategy.calls == [SLOT_1457]
            assert db.orders_all(PORTFOLIO_ID).height == 1
            assert db.trades_all(PORTFOLIO_ID).height == 1
            assert strategy._decision is decision

            # The 15:00 final close is present in the frozen market.  The same
            # real model ranks both closed inputs (14:30 and final) as
            # ASSET_B, so the forming decision above (ASSET_A) cannot have come
            # from either closed bucket.
            final_bars = strategy.load_pool_bars(
                SLOT_1500, include_forming_bar=False, data_bar=SLOT_1500
            )
            final_closes = {
                row["asset"]: float(row["close"])
                for row in final_bars.filter(pl.col("date") == SLOT_1500).iter_rows(named=True)
            }
            assert final_closes == {
                ASSET_A: pytest.approx(A_FINAL, abs=1e-12, rel=0),
                ASSET_B: pytest.approx(B_FINAL, abs=1e-12, rel=0),
            }
            final_ranked = _rank_closed(strategy, SLOT_1500)
            assert final_ranked == [ASSET_B, ASSET_A]
            early_ranked = _rank_closed(strategy, SLOT_1430)
            assert early_ranked == [ASSET_B, ASSET_A]

            # The forming bucket was labelled with the would-be close, and the
            # 15:00 tick normalised the same slot without a second read.
            assert bar_slot_text(SLOT_1500) in {
                row["bar_slot"] for row in tracking.list_bars(RUNTIME_ID, source="actual")
            }
        finally:
            if paper is not None:
                paper.close()
            db.close()
            if previous_db_path:
                db.init(previous_db_path)
