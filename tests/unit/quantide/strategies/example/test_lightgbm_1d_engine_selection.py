"""Regression coverage for explicit ML engine selection and replay warm-up."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import polars as pl
import pytest

from quantide.strategies.example import _ml_support
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy
from tests.unit.quantide.factors.panel_builder import _make_synthetic_panel


def _training_rows(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    frame = pl.DataFrame(
        {
            "factor_z": [float(i) for i in range(count)],
            "label_y": [float(i) / 100 for i in range(count)],
            "date": [dt.date(2024, 1, 1)] * count,
            "asset": ["asset"] * count,
        }
    )
    monkeypatch.setattr(_ml_support, "_training_feature_panel", lambda *args: (["factor_z"], frame))


@pytest.mark.parametrize("count", [8, 29, 30])
def test_requested_lightgbm_missing_never_falls_back_to_ridge(monkeypatch, count):
    _training_rows(monkeypatch, count)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", False)
    ridge = Mock(side_effect=AssertionError("unexpected ridge fallback"))
    monkeypatch.setattr(_ml_support, "_fit_ridge", ridge)
    with pytest.raises(ModuleNotFoundError):
        _ml_support._fit_ml_model(pl.DataFrame(), use_lightgbm=True, feature_cols=["factor"])
    ridge.assert_not_called()


@pytest.mark.parametrize("count", [0, 7, 8, 29])
def test_lightgbm_insufficient_rows_is_explicit(monkeypatch, count):
    _training_rows(monkeypatch, count)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", True)
    ridge = Mock(side_effect=AssertionError("unexpected ridge fallback"))
    monkeypatch.setattr(_ml_support, "_fit_ridge", ridge)
    with pytest.raises(_ml_support.InsufficientTrainingDataError):
        _ml_support._fit_ml_model(pl.DataFrame(), use_lightgbm=True, feature_cols=["factor"])
    ridge.assert_not_called()


def test_explicit_ridge_does_not_require_lightgbm(monkeypatch):
    _training_rows(monkeypatch, 8)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", False)
    model, engine = _ml_support._fit_ml_model(
        pl.DataFrame({"date": [dt.date(2024, 1, 1)]}),
        use_lightgbm=False,
        feature_cols=["factor"],
    )
    assert engine == "Prior-Ridge"
    assert isinstance(model, np.ndarray)
    assert model.shape == (1,)


def _strategy(monkeypatch: pytest.MonkeyPatch, path: str) -> LightGBM1DStrategy:
    position = SimpleNamespace(shares=100, avail=100, price=10.0, mv=1000.0)
    broker = SimpleNamespace(
        portfolio_id="unit-test",
        positions={"600001.SH": position},
        cash=0.0,
        buy_amount=AsyncMock(),
        sell=AsyncMock(),
    )
    strategy = LightGBM1DStrategy(broker, {"fill_mode": "cheat_on_close", "use_lightgbm": True})
    monkeypatch.setattr(strategy, "log", Mock())
    monkeypatch.setattr(strategy, "_is_live_mode", lambda: False)
    monkeypatch.setattr(strategy, "_use_pull_bars", lambda: path == "small")
    monkeypatch.setattr(strategy, "_should_retrain", lambda day: True)
    monkeypatch.setattr(strategy, "_save_model_artifact", Mock())
    day = dt.date(2024, 6, 3)
    panel = pl.DataFrame(
        {
            "date": [day - dt.timedelta(days=2), day - dt.timedelta(days=1), day],
            "factor_z": [0.1, 0.2, 0.3],
        }
    )
    strategy.selected_features = ["factor"]
    if path == "small":
        monkeypatch.setattr(
            strategy, "_small_universe_panel", lambda tm, live: (panel, day, ["factor"])
        )
    else:
        monkeypatch.setattr(strategy, "_replay_panel", lambda tm, live: (panel, day, day))
        monkeypatch.setattr(strategy, "_training_slice", lambda hist, signal: hist)
        monkeypatch.setattr(strategy, "_panel_cache_key", lambda signal: None)
        strategy.future_return_horizon = 1
    return strategy


@pytest.mark.parametrize("path", ["replay", "small"])
async def test_insufficient_training_on_bar_is_retryable_and_preserves_holdings(monkeypatch, path):
    _training_rows(monkeypatch, 8)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", True)
    strategy = _strategy(monkeypatch, path)
    tm = dt.datetime(2024, 6, 3, 14, 58)
    await strategy.on_bar(tm)
    assert strategy._decision["status"] == "awaiting_data"
    assert strategy._model_engine != "Prior-Ridge"
    strategy._save_model_artifact.assert_not_called()
    assert strategy._last_executed_signal_date is None
    strategy.broker.sell.assert_not_awaited()
    strategy.broker.buy_amount.assert_not_awaited()
    await strategy.on_bar(tm)
    assert strategy._decision["status"] == "awaiting_data"
    assert strategy._model_engine != "Prior-Ridge"
    strategy._save_model_artifact.assert_not_called()
    assert strategy._last_executed_signal_date is None
    strategy.broker.sell.assert_not_awaited()


@pytest.mark.parametrize("path", ["replay", "small"])
async def test_missing_lightgbm_propagates_from_on_bar(monkeypatch, path):
    _training_rows(monkeypatch, 40)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", False)
    strategy = _strategy(monkeypatch, path)
    with pytest.raises(ModuleNotFoundError):
        await strategy.on_bar(dt.datetime(2024, 6, 3, 14, 58))
    assert strategy._last_executed_signal_date is None
    strategy.broker.sell.assert_not_awaited()
    strategy.broker.buy_amount.assert_not_awaited()

class _LiveCalendar:
    """Minimal trading calendar the live training paths resolve dates with."""

    day_frames = object()

    def __init__(self, days):
        self._days = sorted(days)

    def shift(self, day, offset, frame_type=None):
        index = self._days.index(day) if day in self._days else 0
        return self._days[max(0, min(len(self._days) - 1, index + offset))]

    def get_trade_dates(self, start, end):
        return [day for day in self._days if start <= day <= end]

    def count_trading_days(self, start, end):
        return 1


def _live_strategy(monkeypatch, panel):
    """Build a live-mode strategy whose panel is prebuilt (no bar fetching)."""
    from quantide.strategies.example import lightgbm_1d

    days = sorted(panel["date"].unique().to_list())
    calendar = _LiveCalendar(days)
    monkeypatch.setattr(lightgbm_1d, "calendar", calendar)
    monkeypatch.setattr(_ml_support, "calendar", calendar)
    broker = SimpleNamespace(portfolio_id="live", positions={}, cash=0.0)
    strategy = LightGBM1DStrategy(
        broker, {"train_window": 45, "future_return_horizon": 3, "features": ["ma20_slope"]}
    )
    strategy.selected_features = ["ma20_slope"]
    strategy._cached_norm_panel = panel
    monkeypatch.setattr(strategy, "_ensure_backtest_panel", lambda day: None)
    monkeypatch.setattr(strategy, "log", Mock())
    monkeypatch.setattr(_ml_support.daily_bars, "_initialized", True)
    return strategy, days


@pytest.mark.parametrize("entry", ["_ensure_live_model", "train_model_for_day"])
def test_live_training_without_labels_never_falls_back_to_ridge(monkeypatch, entry):
    """Startup and overnight retrain skip cleanly when no label has matured (R6)."""
    panel = _make_synthetic_panel(n_days=6, n_assets=3)
    strategy, days = _live_strategy(monkeypatch, panel)
    ridge = Mock(side_effect=AssertionError("unexpected ridge fallback"))
    monkeypatch.setattr(_ml_support, "_fit_ridge", ridge)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", True)

    def no_matured_labels(*args):
        raise _ml_support.InsufficientTrainingDataError("训练样本不足：没有可用的未来收盘收益标签")

    monkeypatch.setattr(_ml_support, "_training_feature_panel", no_matured_labels)

    result = getattr(strategy, entry)(days[-1])

    assert result is False
    assert strategy._model is None
    assert strategy._model_engine != "Prior-Ridge"
    ridge.assert_not_called()


@pytest.mark.parametrize("entry", ["_ensure_live_model", "train_model_for_day"])
def test_live_training_with_too_few_rows_is_explicit(monkeypatch, entry):
    """A mature sample below 30 rows is refused, never fitted by ridge (R6)."""
    panel = _make_synthetic_panel(n_days=30, n_assets=3)
    rows = pl.DataFrame(
        {
            "factor_z": [float(i) for i in range(8)],
            "label_y": [float(i) / 100 for i in range(8)],
            "date": [panel["date"][0]] * 8,
            "asset": ["asset"] * 8,
        }
    )
    strategy, days = _live_strategy(monkeypatch, panel)
    ridge = Mock(side_effect=AssertionError("unexpected ridge fallback"))
    monkeypatch.setattr(_ml_support, "_fit_ridge", ridge)
    monkeypatch.setattr(_ml_support, "_HAS_LIGHTGBM", True)
    monkeypatch.setattr(
        _ml_support, "_training_feature_panel", lambda *args: (["factor_z"], rows)
    )

    result = getattr(strategy, entry)(days[-1])

    assert result is False
    assert strategy._model is None
    assert strategy._model_engine != "Prior-Ridge"
    ridge.assert_not_called()
