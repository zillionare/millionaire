"""AC-6004: reproducible TreeSHAP for the actual 30m run model.

Every assertion here runs against a real LightGBM booster — never a Ridge or
linear stand-in.  The invariants are the ones declared in the design note:
repeat values, raw additivity, normalized additivity, column binding, and the
two independent column-mapping oracles (constant column, single signal).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import textwrap
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

pytest.importorskip("lightgbm")

from quantide.strategies.example._ml_intraday import (
    DEFAULT_DAILY_FEATURES,
    MINUTE_FACTOR_IDS,
    ExplanationUnavailable,
    FeatureBinding,
    MinuteRankModel,
    bind_feature_columns,
    build_minute_panel,
    explain_slot,
    feature_columns,
    standardize_panel,
    training_rows,
)
from quantide.strategies.example.lightgbm_30m import POOL_MIN, LightGBM30mStrategy

SLOTS = (
    dt.time(10, 0),
    dt.time(10, 30),
    dt.time(11, 0),
    dt.time(11, 30),
    dt.time(13, 30),
    dt.time(14, 0),
    dt.time(14, 30),
    dt.time(15, 0),
)


def _assets(count: int = POOL_MIN) -> tuple[str, ...]:
    return tuple(f"{index:06d}.SZ" for index in range(count))


def _pool_bars(assets: tuple[str, ...], days: int = 6) -> pl.DataFrame:
    rows = []
    day = dt.date(2023, 12, 20)
    produced = 0
    while produced < days:
        if day.weekday() < 5:
            for index, asset in enumerate(assets):
                base = 10.0 + index
                for slot_index, slot in enumerate(SLOTS):
                    price = base * (1 + 0.004 * slot_index + 0.001 * produced + 0.002 * index)
                    rows.append(
                        {
                            "date": dt.datetime.combine(day, slot),
                            "asset": asset,
                            "open": price,
                            "high": price * 1.001,
                            "low": price * 0.999,
                            "close": price,
                            "volume": 1000.0 + slot_index,
                            "amount": price * (1000.0 + slot_index),
                            "up_limit": price * 1.1,
                            "down_limit": price * 0.9,
                        }
                    )
            produced += 1
        day += dt.timedelta(days=1)
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def _daily_bars(assets: tuple[str, ...], days: int = 30) -> pl.DataFrame:
    rows = []
    day = dt.date(2023, 12, 1)
    produced = 0
    while produced < days:
        if day.weekday() < 5:
            for index, asset in enumerate(assets):
                price = 10.0 + index + 0.01 * produced
                rows.append(
                    {
                        "date": day,
                        "asset": asset,
                        "open": price,
                        "high": price * 1.01,
                        "low": price * 0.99,
                        "close": price,
                        "volume": 100_000.0,
                        "amount": price * 100_000.0,
                    }
                )
            produced += 1
        day += dt.timedelta(days=1)
    return pl.DataFrame(rows)


def _standardized_panel() -> tuple[pl.DataFrame, dt.datetime]:
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    panel = build_minute_panel(minutes, daily)
    standardized = standardize_panel(panel)
    slot = max(value for value in standardized["date"].to_list())
    return standardized, slot


def _fitted_model(slot: dt.datetime) -> MinuteRankModel:
    standardized, _ = _standardized_panel()
    rows = training_rows(standardized, slot, train_window_bars=480)
    return MinuteRankModel(feature_ids=feature_columns()).fit(rows)


def _slot_frame(standardized: pl.DataFrame, slot: dt.datetime) -> pl.DataFrame:
    return standardized.filter(pl.col("date") == slot)


def test_model_binds_real_factor_names_in_training_order() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    booster = model._model.booster_
    expected = bind_feature_columns(MINUTE_FACTOR_IDS, DEFAULT_DAILY_FEATURES)
    assert model.bindings == expected
    assert booster.feature_name() == list(model.feature_ids)
    assert model.feature_ids == tuple(binding.model_column for binding in expected)
    assert model.raw_feature_ids == (*MINUTE_FACTOR_IDS, *DEFAULT_DAILY_FEATURES)
    assert model.feature_sources[: len(MINUTE_FACTOR_IDS)] == ("30m",) * len(MINUTE_FACTOR_IDS)
    assert model.feature_sources[len(MINUTE_FACTOR_IDS) :] == ("1d",) * len(DEFAULT_DAILY_FEATURES)
    provenance = model.provenance()
    assert provenance["model_ref"] == ""
    assert provenance["origin"] == "run_model"
    assert provenance["feature_columns"] == list(model.feature_ids)
    assert provenance["feature_bindings"][0] == {
        "factor_id": MINUTE_FACTOR_IDS[0],
        "source_interval": "30m",
        "input_column": MINUTE_FACTOR_IDS[0],
        "model_column": f"{MINUTE_FACTOR_IDS[0]}_z",
    }
    assert provenance["feature_bindings"][-1]["factor_id"] == DEFAULT_DAILY_FEATURES[-1]
    assert provenance["feature_bindings"][-1]["input_column"] == f"{DEFAULT_DAILY_FEATURES[-1]}_d1"


def test_treeshap_repeats_to_one_e_minus_twelve() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    first = explain_slot(model, cross, "000000.SZ", slot=slot)
    second = explain_slot(model, cross, "000000.SZ", slot=slot)
    assert first["explanation_kind"] == "treeshap"
    assert first["engine"] == "LightGBM"
    left = np.asarray(first["raw_contributions"], dtype=np.float64)
    right = np.asarray(second["raw_contributions"], dtype=np.float64)
    assert float(np.max(np.abs(left - right))) <= 1e-12
    assert first["raw_prediction"] == pytest.approx(second["raw_prediction"], abs=1e-12)


def test_raw_and_normalized_additivity_hold() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    result = explain_slot(model, cross, "000000.SZ", slot=slot)
    raw_contributions = np.asarray(result["raw_contributions"], dtype=np.float64)
    raw_gap = result["raw_baseline"] + float(np.sum(raw_contributions)) - result["raw_prediction"]
    assert abs(raw_gap) <= 1e-9
    normalized = np.asarray([item["total"] for item in result["features"]], dtype=np.float64)
    normalized_gap = result["baseline"] + float(np.sum(normalized)) - result["score"]
    assert abs(normalized_gap) <= 1e-9


def test_feature_rows_stay_in_model_binding_order() -> None:
    """Rows must line up positionally with the raw contribution vector."""
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    result = explain_slot(model, cross, "000000.SZ", slot=slot)
    rows = result["features"]
    assert [row["raw_feature"] for row in rows] == list(model.raw_feature_ids)
    assert [row["name"] for row in rows] == list(model.feature_ids)
    assert [row["source_interval"] for row in rows] == list(model.feature_sources)
    assert [row["raw_contribution"] for row in rows] == result["raw_contributions"]


def test_constant_column_has_exactly_zero_contribution() -> None:
    standardized, slot = _standardized_panel()
    cross = _slot_frame(standardized, slot)
    constant = model_column = "m30_open_return_z"
    # A feature constant across the whole slot carries no cross-sectional signal.
    frame = cross.with_columns(pl.lit(0.0).alias(model_column))
    rows = training_rows(standardized, slot, train_window_bars=480).with_columns(
        pl.lit(0.0).alias(model_column)
    )
    model = MinuteRankModel(feature_ids=feature_columns()).fit(rows)
    result = explain_slot(model, frame, "000000.SZ", slot=slot)
    by_name = {item["name"]: item for item in result["features"]}
    assert by_name[constant]["raw_contribution"] == 0.0
    assert any(
        abs(item["raw_contribution"]) > 0.0 for name, item in by_name.items() if name != constant
    )


def test_single_signal_column_is_the_dominant_attribution() -> None:
    rng = np.random.default_rng(7)
    features = ("signal_z", "noise_a_z", "noise_b_z")
    x = rng.normal(size=(120, len(features)))
    y = 3.0 * x[:, 0]
    model = MinuteRankModel(feature_ids=features)
    import lightgbm as lgb

    booster = lgb.LGBMRegressor(
        n_estimators=40,
        max_depth=4,
        num_leaves=15,
        learning_rate=0.1,
        n_jobs=1,
        deterministic=True,
        force_row_wise=True,
        random_state=42,
        verbosity=-1,
    )
    booster.fit(x, y, feature_name=list(features))
    model._model = booster
    model.bindings = (
        FeatureBinding("signal_z", "30m", "signal_z", "signal_z"),
        FeatureBinding("noise_a_z", "30m", "noise_a_z", "noise_a_z"),
        FeatureBinding("noise_b_z", "30m", "noise_b_z", "noise_b_z"),
    )
    model.feature_ids = features
    slot = dt.datetime(2024, 1, 2, 15, 0)
    cross = pl.DataFrame(
        {
            "date": [slot] * 4,
            "asset": [f"asset-{index}" for index in range(4)],
            **{name: [float(value) for value in x[:4, col]] for col, name in enumerate(features)},
        }
    )
    result = explain_slot(model, cross, "asset-0", slot=slot)
    dominant = max(result["features"], key=lambda item: abs(item["total"]))
    assert dominant["name"] == "signal_z"
    assert dominant["source_interval"] == "30m"


def test_missing_or_reordered_columns_are_rejected_not_silently_accepted() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    with pytest.raises(ExplanationUnavailable) as missing:
        explain_slot(model, cross.drop("m30_vwap_dev_z"), "000000.SZ", slot=slot)
    assert missing.value.reason == "feature_mismatch"

    # Reordering the frame's columns is fine: selection is by bound name, so the
    # contribution attached to each factor name must not move.
    reordered = cross.select(list(reversed(cross.columns)))
    result = explain_slot(model, reordered, "000000.SZ", slot=slot)
    assert result["explanation_kind"] == "treeshap"
    baseline = explain_slot(model, cross, "000000.SZ", slot=slot)
    by_name = {item["name"]: item["total"] for item in baseline["features"]}
    assert {item["name"]: item["total"] for item in result["features"]} == by_name

    # A model whose declared columns drift from the booster's bound names must refuse.
    model.feature_ids = (*model.feature_ids[:-1], "drifted_z")
    with pytest.raises(ExplanationUnavailable) as drift:
        explain_slot(model, cross, "000000.SZ", slot=slot)
    assert drift.value.reason == "feature_mismatch"


def test_untrained_model_never_reports_a_number_or_model_ref() -> None:
    model = MinuteRankModel(feature_ids=feature_columns())
    cross = pl.DataFrame(
        {
            "date": [dt.datetime(2024, 1, 2, 15, 0)],
            "asset": ["000000.SZ"],
        }
    )
    with pytest.raises(ExplanationUnavailable) as error:
        explain_slot(model, cross, "000000.SZ", slot=dt.datetime(2024, 1, 2, 15, 0))
    assert error.value.reason == "model_not_trained"


def test_slot_and_asset_must_match_the_frozen_input() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    with pytest.raises(ExplanationUnavailable) as wrong_slot:
        explain_slot(model, cross, "000000.SZ", slot=slot - dt.timedelta(minutes=30))
    assert wrong_slot.value.reason == "slot_mismatch"
    with pytest.raises(ExplanationUnavailable) as wrong_asset:
        explain_slot(model, cross, "999999.SZ", slot=slot)
    assert wrong_asset.value.reason == "asset_not_in_slot"


def test_missing_slot_column_is_refused() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot).drop("date")
    with pytest.raises(ExplanationUnavailable) as error:
        explain_slot(model, cross, "000000.SZ", slot=slot)
    assert error.value.reason == "slot_mismatch"


def test_duplicate_asset_is_refused_not_mapped_to_first_row() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    duplicate = pl.concat([cross, cross.filter(pl.col("asset") == "000000.SZ")])
    with pytest.raises(ExplanationUnavailable) as error:
        explain_slot(model, duplicate, "000000.SZ", slot=slot)
    assert error.value.reason == "duplicate_asset"


def test_healthy_reordered_input_still_explains() -> None:
    standardized, slot = _standardized_panel()
    model = _fitted_model(slot)
    cross = _slot_frame(standardized, slot)
    reordered = cross.select(list(reversed(cross.columns)))
    result = explain_slot(model, reordered, "000000.SZ", slot=slot)
    assert result["asset"] == "000000.SZ"
    assert result["slot"] == slot.isoformat()
    assert result["explanation_kind"] == "treeshap"
    baseline = explain_slot(model, cross, "000000.SZ", slot=slot)
    assert {item["name"]: item["total"] for item in result["features"]} == {
        item["name"]: item["total"] for item in baseline["features"]
    }


def _write_factor_plugin(directory, filename: str, factor_id: str, interval: str) -> None:
    (directory / filename).write_text(
        textwrap.dedent(
            f"""
            from quantide.factors.plugins import FactorPlugin

            FACTOR_PLUGIN = FactorPlugin(
                factor_id="{factor_id}",
                display_name="test factor",
                compute=lambda panel: panel["close"],
                required_columns=("close",),
                bar_interval="{interval}",
            )
            """
        ),
        encoding="utf-8",
    )


def test_binding_uses_factor_metadata_not_d1_or_z_suffix(tmp_path, monkeypatch) -> None:
    from quantide.factors import plugins

    _write_factor_plugin(tmp_path, "native.py", "ai_native_d1", "30m")
    _write_factor_plugin(tmp_path, "daily_native.py", "ai_native", "1d")
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    try:
        bindings = bind_feature_columns(("ai_native_d1",), ("ma20_slope",))
        assert [(item.factor_id, item.source_interval) for item in bindings] == [
            ("ai_native_d1", "30m"),
            ("ma20_slope", "1d"),
        ]
        assert [item.input_column for item in bindings] == [
            "ai_native_d1",
            "ma20_slope_d1",
        ]
        assert [item.model_column for item in bindings] == [
            "ai_native_d1_z",
            "ma20_slope_d1_z",
        ]

        # The real strategy path uses the same declared metadata split.
        strategy = LightGBM30mStrategy(
            _Broker(),
            {"pool": list(_assets()), "features": ["ai_native_d1", "ma20_slope"]},
        )
        assert [(item.factor_id, item.source_interval) for item in strategy._bindings] == [
            ("ai_native_d1", "30m"),
            ("ma20_slope", "1d"),
        ]
    finally:
        plugins.clear_plugin_cache()


def test_aligned_column_collision_is_rejected_before_training(tmp_path, monkeypatch) -> None:
    from quantide.factors import plugins

    _write_factor_plugin(tmp_path, "native.py", "ai_native_d1", "30m")
    _write_factor_plugin(tmp_path, "daily_native.py", "ai_native", "1d")
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    try:
        with pytest.raises(ValueError, match="列名冲突"):
            bind_feature_columns(("ai_native_d1",), ("ai_native",))
        with pytest.raises(ValueError, match="列名冲突"):
            LightGBM30mStrategy(
                _Broker(),
                {"pool": list(_assets()), "features": ["ai_native", "ai_native_d1"]},
            )
    finally:
        plugins.clear_plugin_cache()


def test_fitted_model_keeps_native_30m_d1_plugin_and_daily_factor_distinct(
    tmp_path, monkeypatch
) -> None:
    from quantide.factors import plugins

    _write_factor_plugin(tmp_path, "native.py", "ai_native_d1", "30m")
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    try:
        assets = _assets()
        minutes = _pool_bars(assets)
        daily = _daily_bars(assets)
        config = {
            "pool": list(assets),
            "top_k": 2,
            "train_window_bars": 80,
            "retrain_bars": 8,
            "min_history_bars": 8,
            "features": ["ai_native_d1", "bias_5"],
        }
        strategy = _PoolStrategy(_Broker(), config, minutes, daily)
        strategy.log = lambda *args, **kwargs: None
        tz = dt.timezone(dt.timedelta(hours=8))
        day = max(value.date() for value in minutes["date"].to_list())
        for slot in SLOTS:
            asyncio.run(strategy.on_bar(dt.datetime.combine(day, slot, tzinfo=tz)))
        model = strategy._model
        assert model is not None and model.ready
        # A 30m plugin literally named ``ai_native_d1`` is 30m, not a daily
        # alignment; the real daily factor keeps its own raw ID ``bias_5``.
        assert model.raw_feature_ids == ("ai_native_d1", "bias_5")
        assert model.feature_sources == ("30m", "1d")
        assert model.bindings[0].input_column == "ai_native_d1"
        assert model.bindings[1].input_column == "bias_5_d1"
        assert model.feature_ids == ("ai_native_d1_z", "bias_5_d1_z")
        provenance = model.provenance()
        assert provenance["feature_bindings"] == [
            {
                "factor_id": "ai_native_d1",
                "source_interval": "30m",
                "input_column": "ai_native_d1",
                "model_column": "ai_native_d1_z",
            },
            {
                "factor_id": "bias_5",
                "source_interval": "1d",
                "input_column": "bias_5_d1",
                "model_column": "bias_5_d1_z",
            },
        ]
    finally:
        plugins.clear_plugin_cache()


def test_strategy_does_not_advertise_date_based_shap_to_the_legacy_path() -> None:
    from quantide.service import attribution

    # Slot-scoped only: the date-based service path must keep refusing it, so
    # the existing Web/trade-kline and ablation collection stay unchanged.
    assert attribution.attribution_kind(LightGBM30mStrategy) is None
    assert attribution.supports_attribution(LightGBM30mStrategy) is False
    assert LightGBM30mStrategy.DECISION_ATTRIBUTION == "treeshap"


class _Broker:
    kind = "bt"
    portfolio_id = "p1"
    _bt_start = dt.date(2024, 1, 2)
    _bt_end = dt.date(2024, 1, 5)

    def __init__(self) -> None:
        self.positions: dict[str, object] = {}
        self.cash = 1_000_000.0

    async def buy_amount(self, asset, amount, price=0, order_time=None, **kwargs):
        return SimpleNamespace(trades=[object()])

    async def sell(self, asset, shares, price=0, order_time=None, **kwargs):
        return SimpleNamespace(trades=[object()])


class _PoolStrategy(LightGBM30mStrategy):
    def __init__(self, broker, config, minutes, daily):
        super().__init__(broker, config)
        self._minutes = minutes
        self._daily = daily

    def load_pool_bars(self, tm, *, include_forming_bar: bool = False, data_bar=None):
        del include_forming_bar, data_bar
        return self._minutes.filter(pl.col("date") <= tm.replace(tzinfo=None))

    def load_daily_bars(self, tm, *, include_forming_bar: bool = False):
        return self._daily


def test_two_slots_on_the_same_day_stay_distinguishable() -> None:
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    config = {
        "pool": list(assets),
        "top_k": 2,
        "train_window_bars": 80,
        "retrain_bars": 8,
        "min_history_bars": 8,
    }
    strategy = _PoolStrategy(_Broker(), config, minutes, daily)
    strategy.log = lambda *args, **kwargs: None
    tz = dt.timezone(dt.timedelta(hours=8))
    day = max(value.date() for value in minutes["date"].to_list())
    for slot in SLOTS:
        asyncio.run(strategy.on_bar(dt.datetime.combine(day, slot, tzinfo=tz)))
    captured = strategy.explanation_slots()
    assert len(captured) >= 2
    first, second = captured[-2], captured[-1]
    assert first != second
    first_result = strategy.explain_decision("000000.SZ", first)
    second_result = strategy.explain_decision("000000.SZ", second)
    assert first_result["slot"] == first
    assert second_result["slot"] == second
    assert first_result["slot"] != second_result["slot"]
    assert first_result["raw_prediction"] != pytest.approx(second_result["raw_prediction"])
    # Explaining must never retrain: the frozen model instance stays the run's.
    model_before = id(strategy._model)
    strategy.explain_decision("000000.SZ", captured[0])
    assert id(strategy._model) == model_before
    with pytest.raises(ExplanationUnavailable) as unknown:
        strategy.explain_decision("000000.SZ", "2024-01-02T09:00:00")
    assert unknown.value.reason == "slot_mismatch"


def test_explaining_before_any_decision_is_refused_not_faked() -> None:
    assets = _assets()
    strategy = _PoolStrategy(
        _Broker(), {"pool": list(assets)}, _pool_bars(assets), _daily_bars(assets)
    )
    with pytest.raises(ExplanationUnavailable) as error:
        strategy.explain_decision("000000.SZ")
    assert error.value.reason == "no_decision"
