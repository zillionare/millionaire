"""AC-6001 backtest chain: the real runner fills the last slot's final close.

The scenario is the frozen two-asset market used by the AC-6001 close-decision
slice.  Only the last two buckets of 2024-01-02 are hand-chosen:

* ``000001.SZ`` 14:30 = 9.20, 15:00 final = 9.30 (forming = 9.35);
* ``600036.SH`` 14:30 = 27.55, 15:00 final = 27.60 (forming = 27.40).

The deterministic model scores ``-m30_limit_distance`` (a higher close leaves
less room to the daily limit, so it ranks higher).  With these inputs the
15:00 final close ranks ``600036.SH`` first, while a forming snapshot (27.40)
would rank ``000001.SZ`` first.  The 14:30 bucket is a different, earlier
proxy.

This test drives the *real* production chain — ``BacktestRunner`` replaying
closed 30m buckets, ``LightGBM30mStrategy.on_bar`` / ``rebuild_panel`` /
``_rebalance``, and ``BacktestBroker`` order matching.  Test-only injection is
limited to the isolated execution plan, the frozen offline market, the clock
recorder and the deterministic model; successful orders are never mocked.
Before the exchange-time normalization in ``BacktestBroker.set_clock`` this
run raised ``TypeError: can't compare offset-naive and offset-aware
datetimes`` and produced zero orders.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.data.sqlite import db
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS
from quantide.service import backtest_options
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.backtest_options import ExecutionPlan
from quantide.service.runner import BacktestRunner
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
DAY = dt.date(2024, 1, 2)
SLOT_1430 = dt.datetime(2024, 1, 2, 14, 30)
SLOT_1500 = dt.datetime(2024, 1, 2, 15, 0)

A_1430, A_FORMING, A_FINAL = 9.20, 9.35, 9.30
B_1430, B_FORMING, B_FINAL = 27.55, 27.40, 27.60

#: The frozen execution contract under test; production resolution still rejects
#: 30m cheat_on_close until the three surfaces are accepted.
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
PORTFOLIO_ID = "ac6001-backtest-close-chain"


class _LimitDistanceModel:
    """Deterministic ranker: nearer to the daily limit is better."""

    def score(self, cross: pl.DataFrame) -> list[float]:
        return [-float(row["m30_limit_distance"]) for row in cross.iter_rows(named=True)]


class _RecordingBroker(BacktestBroker):
    """Observe each clock input and the broker's stored exchange instant."""

    clocks: list[tuple[dt.datetime, dt.datetime]] = []

    def set_clock(self, dt: dt.datetime) -> None:  # type: ignore[override]
        super().set_clock(dt)
        type(self).clocks.append((dt, self._clock))


class _OracleStrategy(LightGBM30mStrategy):
    """Real strategy with the test plan and a deterministic model injected."""

    instance: _OracleStrategy | None = None
    observed: list[tuple[dt.datetime, dict[str, Any] | None]] = []

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, config, model=_LimitDistanceModel(), execution=PLAN)
        # The model is already fitted; never retrain on this one-day sample.
        self._last_retrain_slot = SLOT_1500
        type(self).instance = self

    async def on_bar(self, tm: dt.datetime) -> None:
        await super().on_bar(tm)
        decision = dict(self._decision) if self._decision is not None else None
        type(self).observed.append((tm, decision))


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


def _install_test_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route only this strategy class through the frozen plan.

    Production ``resolve_execution`` must keep rejecting 30m ``cheat_on_close``;
    the test never relaxes that guard globally.
    """
    original = backtest_options.resolve_execution

    def patched(
        config: dict[str, Any] | None, strategy_cls: type[Any] | None = None
    ) -> ExecutionPlan:
        if strategy_cls is _OracleStrategy:
            return PLAN
        return original(config, strategy_cls)

    monkeypatch.setattr(backtest_options, "resolve_execution", patched)


def _first_open(minutes: pl.DataFrame, asset: str) -> float:
    """Return the session's first 30m open, unchanged by the pinned closes."""
    row = minutes.filter(
        (pl.col("asset") == asset) & (pl.col("date") == dt.datetime(2024, 1, 2, 10, 0))
    )
    return float(row["open"][0])


def test_backtest_fills_the_1500_order_from_the_last_slots_final_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_test_plan(monkeypatch)
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = _frozen_market(scratch)
    _OracleStrategy.observed = []
    _RecordingBroker.clocks = []
    previous_db_path = db.db_path

    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        db.init(tmp_path / "bt.db")
        try:
            asyncio.run(
                BacktestRunner(broker_class=_RecordingBroker).run(
                    _OracleStrategy,
                    dict(CONFIG),
                    start_date=DAY,
                    end_date=DAY,
                    frame_type=FrameType.MIN30,
                    initial_cash=1_000_000,
                    portfolio_id=PORTFOLIO_ID,
                    db_path=str(tmp_path / "bt.db"),
                )
            )

            # --- decisions: only the 15:00 boundary publishes ----------------
            observed = _OracleStrategy.observed
            assert [tm.replace(tzinfo=None) for tm, _ in observed[:-1]] == [
                dt.datetime(2024, 1, 2, hour, minute)
                for hour, minute in (
                    (10, 0),
                    (10, 30),
                    (11, 0),
                    (11, 30),
                    (13, 30),
                    (14, 0),
                    (14, 30),
                )
            ]
            assert all(decision is None for _, decision in observed[:-1]), (
                "every earlier bucket is a look-ahead and must not decide"
            )
            final_tm, final = observed[-1]
            assert final_tm.replace(tzinfo=None) == SLOT_1500
            assert final is not None
            assert final["data_source"] == "final_close"
            assert final["data_cutoff"] == SLOT_1500.isoformat()
            assert final["order_time"] == SLOT_1500.isoformat()
            assert final["targets"] == [ASSET_B]
            assert [row["asset"] for row in final["candidates"]] == [ASSET_B, ASSET_A]

            # --- the 14:30 bucket is present but never used for the decision --
            instance = _OracleStrategy.instance
            assert instance is not None
            panel = instance._panel
            assert panel is not None
            close_1430 = panel.filter(pl.col("date") == SLOT_1430)
            close_1500 = panel.filter(pl.col("date") == SLOT_1500)
            assert close_1430.height == 2
            assert close_1500.height == 2

            # The feature is close / first_open - 1, so the pinned closes are
            # directly visible in the panel the model scored.
            for asset, final_close, early_close in (
                (ASSET_A, A_FINAL, A_1430),
                (ASSET_B, B_FINAL, B_1430),
            ):
                base = _first_open(minutes, asset)
                final_feature = final_close / base - 1.0
                early_feature = early_close / base - 1.0
                value = close_1500.filter(pl.col("asset") == asset)["m30_open_return"][0]
                assert value == pytest.approx(final_feature)
                early_value = close_1430.filter(pl.col("asset") == asset)["m30_open_return"][0]
                assert early_value == pytest.approx(early_feature)
                assert early_feature != pytest.approx(final_feature)

            # The forming snapshot was never injected into the backtest panel.
            forming_features = {
                asset: value / _first_open(minutes, asset) - 1.0
                for asset, value in ((ASSET_A, A_FORMING), (ASSET_B, B_FORMING))
            }
            for asset, forming_feature in forming_features.items():
                value = close_1500.filter(pl.col("asset") == asset)["m30_open_return"][0]
                assert value != pytest.approx(forming_feature)

            loaded = instance.load_pool_bars(
                SLOT_1500, include_forming_bar=False, data_bar=SLOT_1500
            )
            loaded_rows = loaded.filter(
                pl.col("asset").is_in([ASSET_A, ASSET_B]) & (pl.col("date") == SLOT_1500)
            )
            assert loaded_rows.height == 2
            loaded_closes = {
                row["asset"]: float(row["close"]) for row in loaded_rows.iter_rows(named=True)
            }
            # Adjusted closes may carry a float representation tail
            # (27.600000000000005); compare against the hand-written price with a
            # fixed absolute tolerance and no relative slack.
            assert loaded_closes == {
                ASSET_A: pytest.approx(A_FINAL, abs=1e-12, rel=0),
                ASSET_B: pytest.approx(B_FINAL, abs=1e-12, rel=0),
            }
            assert A_FORMING not in loaded_closes.values()
            assert B_FORMING not in loaded_closes.values()

            # --- one real order and one real fill at the 15:00 final close ---
            orders = db.orders_all(PORTFOLIO_ID)
            trades = db.trades_all(PORTFOLIO_ID)
            assert orders.height == 1
            assert trades.height == 1
            order = orders.row(0, named=True)
            trade = trades.row(0, named=True)
            assert order["asset"] == ASSET_B
            assert order["tm"].replace(tzinfo=None) == SLOT_1500
            assert trade["asset"] == ASSET_B
            assert trade["price"] == pytest.approx(B_FINAL)
            assert trade["tm"].replace(tzinfo=None) == SLOT_1500
            assert trade["shares"] == pytest.approx(order["shares"])

            # --- the clock boundary normalized the strategy's naive instant --
            naive_calls = [
                (raw, stored) for raw, stored in _RecordingBroker.clocks if raw.tzinfo is None
            ]
            assert naive_calls, "the strategy submits naive exchange-local times"
            for raw, stored in naive_calls:
                assert stored.tzinfo is not None
                assert stored.replace(tzinfo=None) == raw
            final_order_clock = [
                stored
                for raw, stored in _RecordingBroker.clocks
                if raw.tzinfo is None and raw == SLOT_1500
            ]
            assert final_order_clock
            assert final_order_clock[-1].tzinfo is not None
            assert final_order_clock[-1].replace(tzinfo=None) == SLOT_1500
        finally:
            db.close()
            if previous_db_path:
                db.init(previous_db_path)
