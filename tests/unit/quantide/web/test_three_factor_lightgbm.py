"""Web studio: three acceptance factors train one LightGBM model and rank stocks.

This is the repeatable counterpart of the manual mini-two acceptance run.  It
covers the chain a studio user actually drives:

    FactorPreset (3 external factors)
        -> preset.to_config()["features"]
        -> MLMomentumReversalStrategy.select_stocks(...)
        -> LightGBM fit + cross-sectional ranking

The wind-tunnel PASS gate has its own coverage (``test_v05_ai_studio.py`` plus
the real badge records), so this module isolates the training path: the exact
feature set must reach the model, the engine must really be LightGBM, and the
ranking must be a deterministic function of all three factors.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import polars as pl
import pytest

from quantide.factors.plugins import FactorPlugin, clear_plugin_cache
from quantide.service.factor_presets import FactorPreset
from quantide.strategies.example.ml_momentum_reversal import MLMomentumReversalStrategy

try:
    import lightgbm as _lightgbm  # noqa: F401

    HAS_LIGHTGBM = True
except ImportError:  # pragma: no cover - only without the optional dependency
    HAS_LIGHTGBM = False

FACTORS = ("accept_probe_ma20dev", "accept_probe_volatility10", "accept_probe_volratio")

pytestmark = pytest.mark.skipif(not HAS_LIGHTGBM, reason="lightgbm 未安装")


def _bars(days: int = 90, assets: int = 24) -> pl.DataFrame:
    """Deterministic daily bars with volume so all three factors are defined."""
    rng = np.random.default_rng(20261121)
    dates: list[dt.date] = []
    cursor = dt.date(2024, 1, 2)
    while len(dates) < days:
        if cursor.weekday() < 5:
            dates.append(cursor)
        cursor += dt.timedelta(days=1)
    rows = []
    for index in range(assets):
        close = 10.0 + index * 0.6
        volume = 1_000_000.0 + index * 25_000.0
        for day in dates:
            previous = close
            close = max(1.0, previous * (1.0 + float(rng.normal(0.0006, 0.016))))
            volume = max(1.0, volume * (1.0 + float(rng.normal(0.0, 0.09))))
            rows.append(
                {
                    "date": day,
                    "asset": f"{600000 + index:06d}.SH",
                    "open": previous,
                    "high": max(previous, close) * 1.004,
                    "low": min(previous, close) * 0.996,
                    "close": close,
                    "volume": volume,
                    "amount": volume * close,
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": previous * 1.1,
                    "down_limit": previous * 0.9,
                }
            )
    return pl.DataFrame(rows).sort(["asset", "date"])


def _acceptance_plugins() -> tuple[FactorPlugin, ...]:
    """Return the three acceptance factor formulas as in-process plugins."""
    return (
        FactorPlugin(
            factor_id=FACTORS[0],
            display_name="ma20dev",
            compute=lambda panel: panel["close"] / panel["close"].rolling_mean(20) - 1.0,
            required_columns=("close",),
            warmup_bars=19,
            direction="negative",
            formula="close / MA20(close) - 1",
            principle="probe",
            example="probe",
        ),
        FactorPlugin(
            factor_id=FACTORS[1],
            display_name="volatility10",
            compute=lambda panel: panel["close"].pct_change().rolling_std(10, ddof=1),
            required_columns=("close",),
            warmup_bars=10,
            direction="negative",
            formula="std(close/prev_close-1, 10)",
            principle="probe",
            example="probe",
        ),
        FactorPlugin(
            factor_id=FACTORS[2],
            display_name="volratio",
            compute=lambda panel: (
                panel["volume"].rolling_mean(5) / panel["volume"].rolling_mean(20) - 1.0
            ),
            required_columns=("open", "high", "low", "close", "volume"),
            warmup_bars=19,
            direction="nonlinear",
            formula="MA5(volume) / MA20(volume) - 1",
            principle="probe",
            example="probe",
        ),
    )


@pytest.fixture(autouse=True)
def _explicit_synthetic_calendar(monkeypatch):
    """Give the label builder an authoritative session calendar.

    ``compute_future_close_return_labels`` maps each signal date to the exact
    session ``horizon`` days later; without a loaded calendar every forward
    label is null and training raises ``InsufficientTrainingDataError``.
    """
    from quantide.strategies.example import _ml_support

    class _Calendar:
        day_frames = object()

        def __init__(self) -> None:
            cursor = dt.date(2024, 1, 1)
            self.days = []
            while cursor <= dt.date(2024, 12, 31):
                if cursor.weekday() < 5:
                    self.days.append(cursor)
                cursor += dt.timedelta(days=1)

        def get_trade_dates(self, start, end):
            return tuple(day for day in self.days if start <= day <= end)

    monkeypatch.setattr(_ml_support, "calendar", _Calendar())


@pytest.fixture
def acceptance_factors(monkeypatch) -> tuple[FactorPlugin, ...]:
    """Make the three probe factors discoverable without touching the real dir."""
    plugins = _acceptance_plugins()
    discovery = type(
        "Discovery",
        (),
        {
            "plugins": plugins,
            "skipped": (),
            "by_id": lambda self, factor_id: next(
                (item for item in plugins if item.factor_id == factor_id), None
            ),
        },
    )()
    monkeypatch.setattr("quantide.factors.registry.discovery", lambda: discovery)
    monkeypatch.setattr(
        "quantide.factors.registry.discover_factor_plugins", lambda *a, **k: discovery
    )
    monkeypatch.setattr(
        "quantide.factors.plugins.discover_factor_plugins", lambda *a, **k: discovery
    )
    clear_plugin_cache()
    yield plugins
    clear_plugin_cache()


def _preset(features: tuple[str, ...] = FACTORS) -> FactorPreset:
    return FactorPreset(
        preset_id="accept_probe_combo",
        name="验收三因子日线组合",
        description="",
        strategy_id="MLMomentumReversalStrategy",
        bar_interval="1d",
        features=features,
        label_kind="raw_return",
    )


def _selection_config(preset: FactorPreset) -> dict[str, object]:
    config = dict(MLMomentumReversalStrategy.default_config())
    config.update(preset.to_config())
    config.update(
        {
            "top_k": 5,
            "universe_size": 2000,
            "train_window": 45,
            "retrain_days": 5,
            "future_return_horizon": 3,
            "use_lightgbm": True,
        }
    )
    return config


def _ranked(config: dict[str, object]) -> list[dict[str, object]]:
    return MLMomentumReversalStrategy.select_stocks(bars_df=_bars(), config=config)


def test_preset_carries_exactly_the_three_factors_into_strategy_config() -> None:
    config = _selection_config(_preset())

    assert config["features"] == list(FACTORS)
    assert config["bar_interval"] == "1d"
    assert config["label_kind"] == "raw_return"
    assert config["use_lightgbm"] is True


def test_three_factor_selection_fits_lightgbm_and_ranks_candidates(
    acceptance_factors: tuple[FactorPlugin, ...],
) -> None:
    """The real strategy path trains on all three factors and ranks stocks."""
    candidates = _ranked(_selection_config(_preset()))

    assert candidates, "LightGBM selection returned no candidates"
    assert len(candidates) <= 5
    assert {item["model_engine"] for item in candidates} == {"LightGBM"}
    assert [item["rank"] for item in candidates] == list(range(1, len(candidates) + 1))
    scores = [float(item["ml_score"]) for item in candidates]
    assert scores == sorted(scores, reverse=True)
    for item in candidates:
        assert item["asset"]
        assert item["as_of_date"] == max(day.isoformat() for day in _bars()["date"].unique())


def test_three_factor_selection_is_deterministic(
    acceptance_factors: tuple[FactorPlugin, ...],
) -> None:
    """Same bars and seed must rank the same stocks in the same order."""
    config = _selection_config(_preset())

    first = _ranked(config)
    second = _ranked(config)

    assert [item["asset"] for item in first] == [item["asset"] for item in second]
    assert [item["ml_score"] for item in first] == [item["ml_score"] for item in second]


@pytest.mark.parametrize("dropped", FACTORS)
def test_dropping_any_factor_changes_the_ranking(
    acceptance_factors: tuple[FactorPlugin, ...], dropped: str
) -> None:
    """Every one of the three factors must reach the model, not be ignored."""
    combined = [item["asset"] for item in _ranked(_selection_config(_preset()))]
    reduced = [
        item["asset"]
        for item in _ranked(
            _selection_config(_preset(tuple(name for name in FACTORS if name != dropped)))
        )
    ]

    assert reduced != combined
