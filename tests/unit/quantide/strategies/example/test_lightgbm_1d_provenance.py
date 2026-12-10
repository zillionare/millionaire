"""Daily model provenance survives fitting, persistence and decision publication."""

from __future__ import annotations

import datetime as dt
from contextvars import Context

import polars as pl
import pytest

from quantide.service.model_store import model_store
from quantide.strategies.example import _ml_observability, _ml_support
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
from tests.unit.quantide.factors.panel_builder import _make_synthetic_panel


def test_fit_provenance_is_not_consumed_by_another_context(monkeypatch):
    contexts = [Context(), Context()]
    monkeypatch.setattr(_ml_observability, "fit_training_frame", lambda *args: (None, "test", None))
    monkeypatch.setattr(
        _ml_observability, "training_provenance", lambda _, frame, horizon: {"rows": frame.height}
    )
    for count, ctx in enumerate(contexts, start=1):
        ctx.run(_ml_observability.fit_ml_model_with_provenance, pl.DataFrame({"x": range(count)}))
    for count, ctx in enumerate(contexts, start=1):
        assert ctx.run(_ml_observability.take_last_provenance) == {"rows": count}
        assert ctx.run(_ml_observability.take_last_provenance) == {}


class _Broker:
    portfolio_id = "provenance-test"
    positions = {}
    _bt_start = dt.date(2024, 1, 2)


@pytest.mark.asyncio
async def test_provenance_and_full_ranking_survive_model_reload(tmp_path, monkeypatch):
    panel = _make_synthetic_panel(n_days=40, n_assets=4).with_columns(
        (pl.col("close") / 10).alias("example_z")
    )
    dates = sorted(panel["date"].unique().to_list())

    class Calendar:
        day_frames = object()

        def get_trade_dates(self, start, end):
            return [day for day in dates if start <= day <= end]

    monkeypatch.setattr(_ml_support, "calendar", Calendar())
    monkeypatch.setattr(model_store, "root", tmp_path)
    config = {"train_window": 20, "future_return_horizon": 3, "top_k": 2}
    strategy = LightGBM1DStrategy(_Broker(), config)
    strategy.use_lightgbm = False
    strategy._train_rank_model(panel, dates[-1], ["example"])

    expected_fit = {
        "train_start": dates[16].isoformat(),
        "matured_train_end": dates[35].isoformat(),
        "exit_end": dates[38].isoformat(),
        "panel_cutoff": dates[38].isoformat(),
        "fitted_rows": 80,
        "fitted_assets": 4,
    }
    assert strategy._model is not None
    assert {key: strategy.provenance()[key] for key in expected_fit} == expected_fit
    ref = strategy._model_ref
    assert ref
    _, metadata = model_store.load_ref(ref)
    assert metadata is not None
    assert {key: metadata.extra[key] for key in expected_fit} == expected_fit
    assert metadata.train_end == dates[38].isoformat()
    assert metadata.effective_from == dates[-1].isoformat()

    reloaded = LightGBM1DStrategy(_Broker(), config)
    # This offline provenance check reloads the ridge artifact it just saved, so
    # the instance must explicitly opt out of the fixed LightGBM production path.
    reloaded.use_lightgbm = False
    assert reloaded._load_model_from_store(dates[-1], model_ref=ref)
    assert reloaded.provenance() == strategy.provenance()
    reloaded.selected_features = ["example"]
    monkeypatch.setattr(reloaded, "_use_pull_bars", lambda: False)
    monkeypatch.setattr(reloaded, "_replay_panel", lambda tm, live: (panel, dates[-1], dates[-1]))
    monkeypatch.setattr(reloaded, "_replay_rank_ready", lambda *args: True)
    monkeypatch.setattr(reloaded, "_in_decision_window", lambda tm: True)
    monkeypatch.setattr(reloaded, "_resolve_signal_date", lambda tm: dates[-1])

    async def no_orders(*args):
        return set()

    monkeypatch.setattr(reloaded, "_sell_non_targets", no_orders)
    monkeypatch.setattr(reloaded, "_buy_target_candidates", no_orders)
    await reloaded.on_bar(dt.datetime.combine(dates[-1], dt.time(14, 57)))
    decision = reloaded._decision
    assert decision is not None
    assert decision["provenance"] == strategy.provenance()
    ranking = decision["full_ranking"]
    assert len(ranking) == 4 > strategy.top_k
    assert {row["asset"] for row in ranking} == set(panel["asset"].unique().to_list())
    assert ranking == sorted(ranking, key=lambda row: (-row["ml_score"], row["asset"]))
    assert decision["targets"] == [row["asset"] for row in ranking[:2]]
