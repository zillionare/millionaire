"""Regression: a backtest panel must refresh on every session, not every rebalance.

A daily decision can only read sessions that were already closed.  The panel
prefetch asks for the whole rebalance window, but the backtest bar view cuts the
right edge back to the running session.  Treating the *requested* end as the
panel's edge froze the cross-section, the training sample and every retrain for
``universe_rebalance_days`` sessions at a time (R1).

This drives the real ``BacktestRunner`` on a local market with more symbols than
the small on-demand path allows, so ``_replay_panel`` is the code under test.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.data import init_data
from quantide.strategies.example import _ml_support
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy


def strategy_calendar() -> Any:
    """Return the calendar the strategy itself reads, kept in sync with reloads."""
    from quantide.strategies.example import lightgbm_1d

    return lightgbm_1d.calendar


#: More than the 10-symbol cap that switches ``_use_pull_bars`` on.
ASSETS = [
    "000001.SZ",
    "000002.SZ",
    "000063.SZ",
    "000100.SZ",
    "000157.SZ",
    "000166.SZ",
    "000333.SZ",
    "000338.SZ",
    "000425.SZ",
    "000538.SZ",
    "000568.SZ",
    "000596.SZ",
    "000625.SZ",
    "000651.SZ",
    "000725.SZ",
    "000768.SZ",
    "000776.SZ",
    "000786.SZ",
    "000858.SZ",
    "000876.SZ",
]
START = dt.date(2024, 1, 2)
END = dt.date(2024, 3, 14)
REBALANCE_DAYS = 20
RETRAIN_DAYS = 5


def _write_partitions(frame: pl.DataFrame, root: Path) -> None:
    stamped = frame.with_columns(
        pl.col("date").dt.year().alias("_year"), pl.col("date").dt.month().alias("_month")
    )
    for (year, month), part in stamped.group_by(["_year", "_month"], maintain_order=True):
        target = (
            root
            / f"partition_key_year={int(year)}"
            / f"partition_key_month={int(month):02d}"
            / "part-0.parquet"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        part.drop(["_year", "_month"]).sort(["date", "asset"]).write_parquet(target)


def _seed_market(home: Path) -> Path:
    """Seed a self-contained local store with a deterministic multi-asset market."""
    calendar = (
        pl.read_parquet(Path(__file__).resolve().parents[4] / "assets/baseline_calendar.parquet")
        .filter(
            (pl.col("is_open") == 1)
            & (pl.col("date") >= dt.date(2023, 9, 1))
            & (pl.col("date") <= END)
        )
        .select(pl.col("date").cast(pl.Date), pl.col("is_open").cast(pl.Int64))
        .sort("date")
    )
    sessions = calendar["date"].to_list()
    data = home / "data"
    data.mkdir(parents=True, exist_ok=True)
    calendar.write_parquet(data / "calendar.parquet")
    pl.DataFrame(
        {
            "asset": ASSETS,
            "name": [f"标的{index:02d}" for index in range(len(ASSETS))],
            "pinyin": [f"BD{index:02d}" for index in range(len(ASSETS))],
            "list_date": [dt.date(2000, 1, 4)] * len(ASSETS),
            "delist_date": [None] * len(ASSETS),
        }
    ).with_columns(
        pl.col("list_date").cast(pl.Date), pl.col("delist_date").cast(pl.Date)
    ).write_parquet(data / "stock_list.parquet")

    rows: list[dict[str, Any]] = []
    basics: list[dict[str, Any]] = []
    limits: list[dict[str, Any]] = []
    adjustments: list[dict[str, Any]] = []
    for asset_index, asset in enumerate(ASSETS):
        base = 8.0 + asset_index
        for day_index, day in enumerate(sessions):
            wave = 1.0 + 0.04 * ((day_index + asset_index * 3) % 11) / 11.0
            drift = 1.0 + 0.0015 * day_index * (1 if asset_index % 2 == 0 else -1)
            price = round(base * wave * drift, 2)
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": price,
                    "high": round(price * 1.02, 2),
                    "low": round(price * 0.98, 2),
                    "close": price,
                    "volume": 1_000_000.0 + 10_000.0 * asset_index,
                    "amount": price * (1_000_000.0 + 10_000.0 * asset_index),
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": round(price * 1.1, 2),
                    "down_limit": round(price * 0.9, 2),
                }
            )
            limits.append(
                {
                    "date": day,
                    "asset": asset,
                    "up_limit": round(price * 1.1, 2),
                    "down_limit": round(price * 0.9, 2),
                }
            )
            adjustments.append({"date": day, "asset": asset, "adj_factor": 1.0})
            basics.append(
                {
                    "date": day,
                    "asset": asset,
                    "total_mv": 1.0e10 + 1.0e8 * asset_index,
                    "circ_mv": 8.0e9 + 1.0e8 * asset_index,
                }
            )

    _write_partitions(pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date)), data / "bars/daily")
    _write_partitions(pl.DataFrame(limits), data / "limit_price")
    pl.DataFrame(adjustments).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
        data / "adj_factor.parquet"
    )
    pl.DataFrame(basics).with_columns(pl.col("date").cast(pl.Date)).write_parquet(
        data / "daily_basic.parquet"
    )
    return home


class _DecisionRecorder(LightGBM1DStrategy):
    """Record each session's published decision for the assertions below."""

    decisions: list[dict[str, Any]] = []
    training_frames: list[tuple[dt.date, dt.date, dt.date]] = []

    async def on_bar(self, tm: dt.datetime) -> None:
        await super().on_bar(tm)
        if self._decision is not None:
            type(self).decisions.append(
                {"session": tm.date(), **{k: v for k, v in self._decision.items()}}
            )

    def _save_model_artifact(self, model, engine, training_frame, *, effective_from):
        if training_frame is not None and not training_frame.is_empty():
            dates = training_frame["date"]
            type(self).training_frames.append(
                (effective_from, dates.min(), dates.max())
            )
        return super()._save_model_artifact(
            model, engine, training_frame, effective_from=effective_from
        )


@pytest.fixture
def panel_profile(tmp_path):
    """The synthetic market must have its own persisted data-gap registry."""
    from quantide.config.paths import set_app_config_dir_override

    previous = set_app_config_dir_override(tmp_path / "profile")
    try:
        yield
    finally:
        set_app_config_dir_override(previous)


@pytest.mark.asyncio
async def test_backtest_panel_refreshes_every_session_and_retrains_on_new_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, panel_profile
) -> None:
    """Every session decides on its own bar; retraining keeps picking up new ones."""
    from quantide.service import model_store as model_store_module
    from quantide.service.runner import BacktestRunner

    market = _seed_market(tmp_path / "market")
    monkeypatch.setattr(model_store_module.model_store, "root", tmp_path / "models")
    monkeypatch.setattr("quantide.config.settings.get_data_home", lambda: str(market))
    db_path = tmp_path / "backtest.db"
    init_data(market, init_db=True, db_path=db_path, fetch_missing=False)
    _ml_support._PANEL_CACHE.clear()
    _ml_support._LABEL_CACHE.clear()
    _DecisionRecorder.decisions = []
    _DecisionRecorder.training_frames = []

    config = {
        "top_k": 3,
        "universe_size": 20,
        "universe_rebalance_days": REBALANCE_DAYS,
        "train_window": 45,
        "future_return_horizon": 3,
        "retrain_days": RETRAIN_DAYS,
        "features": ["ma20_slope", "bias_5", "vol_ratio_5_20"],
        "fill_mode": "next_open",
        "symbols": ASSETS,
        "slippage": 0.0,
    }
    db_path = tmp_path / "backtest.db"
    await BacktestRunner().run(
        _DecisionRecorder,
        config,
        START,
        END,
        frame_type=FrameType.DAY,
        initial_cash=1_000_000,
        portfolio_id="r1-panel-refresh",
        db_path=str(db_path),
    )

    decisions = _DecisionRecorder.decisions
    assert len(decisions) > 40, "expected one decision per session"
    stale = [
        row
        for row in decisions
        if row["status"] in {"ready", "empty"} and row["data_cutoff"] != row["session"].isoformat()
    ]
    assert stale == [], f"{len(stale)} sessions reused a stale cross-section"

    # Retraining must consume the newly matured sessions, not one frozen window.
    assert len(_DecisionRecorder.training_frames) > 2
    train_ends = [frame[2] for frame in _DecisionRecorder.training_frames]
    assert train_ends == sorted(train_ends)
    assert len(set(train_ends)) > 1
    assert max(train_ends) > decisions[0]["session"]

    # The universe itself only rebalances every ``universe_rebalance_days``.
    strategy = _DecisionRecorder(
        type("_Broker", (), {"_bt_end": END, "positions": {}, "cash": 0.0})(), config
    )
    builds = strategy._replay_panel_builds(START, END)
    assert len(builds) < len(decisions)
    calendar = strategy_calendar()
    for start, end in builds[:-1]:
        assert end == calendar.shift(start, REBALANCE_DAYS, FrameType.DAY)
    assert builds[-1][1] == END
    assert [start for start, _ in builds] == sorted({start for start, _ in builds})
