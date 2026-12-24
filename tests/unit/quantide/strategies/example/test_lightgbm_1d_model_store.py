"""ML 策略模型落盘/加载测试。"""

from __future__ import annotations

import datetime

import polars as pl

from quantide.service import model_store as model_store_module
from quantide.strategies.example.lightgbm_1d import (
    LightGBM1DStrategy,
)


class _Broker:
    portfolio_id = "test-model"
    positions = {}


def test_strategy_saves_and_loads_latest_model(tmp_path, monkeypatch):
    monkeypatch.setattr(model_store_module.model_store, "root", tmp_path)
    strategy = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    training = pl.DataFrame(
        {
            "date": [datetime.date(2026, 10, 24)],
            "asset": ["000001.SZ"],
        }
    )
    strategy._save_model_artifact(
        {"model": "v1"},
        "LightGBM",
        training,
        effective_from=datetime.date(2026, 10, 27),
    )
    assert strategy._model_train_end == datetime.date(2026, 10, 24)
    assert strategy._model_effective_from == datetime.date(2026, 10, 27)

    reloaded = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    assert reloaded._load_model_from_store(datetime.date(2026, 10, 27)) is True
    assert reloaded._model == {"model": "v1"}
    assert reloaded._model_train_end == datetime.date(2026, 10, 24)


def test_strategy_rejects_future_effective_model(tmp_path, monkeypatch):
    monkeypatch.setattr(model_store_module.model_store, "root", tmp_path)
    strategy = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    training = pl.DataFrame(
        {
            "date": [datetime.date(2026, 10, 27)],
            "asset": ["000001.SZ"],
        }
    )
    strategy._save_model_artifact(
        {"model": "v2"},
        "LightGBM",
        training,
        effective_from=datetime.date(2026, 10, 28),
    )

    reloaded = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    assert reloaded._load_model_from_store(datetime.date(2026, 10, 27)) is False
    assert reloaded._model is None
    assert reloaded._model_pending is True


def test_strategy_rejects_model_with_invalid_dates(tmp_path, monkeypatch):
    monkeypatch.setattr(model_store_module.model_store, "root", tmp_path)
    strategy = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    training = pl.DataFrame(
        {"date": [datetime.date(2026, 10, 24)], "asset": ["000001.SZ"]}
    )
    strategy._save_model_artifact(
        {"model": "bad-metadata"},
        "LightGBM",
        training,
        effective_from=datetime.date(2026, 10, 27),
    )
    metadata = model_store_module.model_store.metadata(strategy._model_key)
    assert metadata is not None
    metadata.effective_from = "not-a-date"
    model_store_module.model_store.save(
        key=strategy._model_key, model={"model": "bad-metadata"}, metadata=metadata
    )

    reloaded = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    assert reloaded._load_model_from_store(datetime.date(2026, 10, 27)) is False
    assert reloaded._model is None

def test_load_rejects_prior_ridge_artifact_when_lightgbm_is_required(tmp_path, monkeypatch):
    """The fixed LightGBM strategy never scores a stored Prior-Ridge model (R6)."""
    monkeypatch.setattr(model_store_module.model_store, "root", tmp_path)
    saver = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    training = pl.DataFrame(
        {"date": [datetime.date(2026, 10, 24)], "asset": ["000001.SZ"]}
    )
    saver._save_model_artifact(
        {"engine": "ridge"},
        "Prior-Ridge",
        training,
        effective_from=datetime.date(2026, 10, 27),
    )

    reloaded = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    assert reloaded._load_model_from_store(datetime.date(2026, 10, 27)) is False
    assert reloaded._model is None
    assert reloaded._model_pending is True
    assert reloaded._model_engine != "Prior-Ridge"

    # An offline comparison that explicitly opts out may still reload it.
    offline = LightGBM1DStrategy(_Broker(), {"retrain_days": 5})
    offline.use_lightgbm = False
    assert offline._load_model_from_store(datetime.date(2026, 10, 27)) is True
    assert offline._model == {"engine": "ridge"}
    assert offline._model_engine == "Prior-Ridge"


def test_overnight_model_neither_uses_nor_replaces_future_version(tmp_path, monkeypatch):
    from quantide.strategies.example import lightgbm_1d as module

    store = model_store_module.model_store
    monkeypatch.setattr(store, "root", tmp_path)
    strategy = LightGBM1DStrategy(_Broker(), {"fill_mode": "next_open"})
    prior, day, future = [datetime.date(2026, 10, d) for d in (26, 27, 28)]
    panel = pl.DataFrame({"date": [prior, day, future], "asset": ["000001.SZ"] * 3})
    strategy._save_model_artifact(
        {"model": "future"}, "LightGBM", panel.head(2), effective_from=future
    )
    future_ref = strategy._model_ref
    assert strategy._load_model_from_store(future)
    monkeypatch.setattr(module.daily_bars, "_initialized", True)
    monkeypatch.setattr(strategy, "_panel_cache_key", lambda day: ())
    monkeypatch.setattr(
        strategy, "_ensure_backtest_panel", lambda d: setattr(strategy, "_cached_norm_panel", panel)
    )
    trained = []

    def fit(frame, **kwargs):
        trained.extend(frame["date"].to_list())
        return {"model": "as_of"}, "LightGBM"

    monkeypatch.setattr(module, "_fit_ml_model", fit)
    assert strategy.prepare_replay_model(day)
    assert trained == [prior]
    assert strategy._model == {"model": "as_of"}
    assert strategy._model_effective_from == day
    assert store.load_ref(strategy._model_ref)[0] == strategy._model
    assert store.load(strategy._model_key)[0] == {"model": "future"}
    strategy.config["_model_ref"] = future_ref
    assert not strategy.prepare_replay_model(day)
    assert strategy._model is None
    assert trained == [prior]
