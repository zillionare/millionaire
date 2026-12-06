"""AC-6004 first slice: strict ``LightGBM30mStrategy`` source-interval ablation.

The contract under test is "baseline vs the same experiment with every ``1d``
source factor removed".  It is only comparable when the effective configuration
matches apart from the declared factor set and both runs replay the *same*
content-hashed market snapshot, so the tests below separate:

* fast contract rejections (empty subset, non-``1d`` removal, changed params,
  changed pool/top-k/training window, snapshot pin mismatch);
* one real end-to-end comparison on an isolated fixed local market, asserting
  the report states kept/removed factors, snapshot identity and deltas, and that
  each run's actual model/slot TreeSHAP is attached with real contributions and
  predictions (reproducible, same-day slots kept independent, no removed-factor
  contribution in the variant).
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from quantide.data.sqlite import db
from quantide.service import ablation_contract, ablation_strict, research_backtest, research_cli
from quantide.service.ablation_contract import AblationContractError
from quantide.service.factor_presets import FactorPreset, save_preset
from quantide.service.research_backtest import AblationStudySpec, run_ablation
from quantide.strategies.example._ml_intraday import DEFAULT_DAILY_FEATURES
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy
from tests.e2e.support.minute_seed import minute_bars_from_daily

REPO = Path(__file__).resolve().parents[4]
CALENDAR = REPO / "tests" / "assets" / "baseline_calendar.parquet"
ASSETS = tuple(f"{index:06d}.SZ" for index in range(20))
MINUTE_FEATURES = ("m30_open_return", "m30_vwap_dev", "m30_volume_ratio")
DAILY_FEATURES = tuple(DEFAULT_DAILY_FEATURES)
START = dt.date(2024, 5, 6)
END = dt.date(2024, 5, 15)
PARAMS: dict[str, Any] = {
    "pool": list(ASSETS),
    "top_k": 3,
    "train_window_bars": 480,
    "retrain_bars": 40,
    "min_history_bars": 60,
    "fill_mode": "next_open",
    "slippage": 0.001,
}


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never bootstrap a real store from the ablation tests."""
    monkeypatch.setattr(research_cli, "_ensure_data", lambda: None)


@pytest.fixture
def preset_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from quantide.service import factor_presets

    home = tmp_path / "config"
    home.mkdir()
    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: home)
    return home


def _daily_frame(sessions: list[dt.date]) -> pl.DataFrame:
    rows = []
    for day_index, day in enumerate(sessions):
        for asset_index, asset in enumerate(ASSETS):
            price = 10.0 + asset_index * 0.05 + 0.002 * day_index
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": price,
                    "high": price * 1.01,
                    "low": price * 0.99,
                    "close": price * (1.0 + 0.001 * asset_index),
                    "volume": 100_000.0,
                    "amount": price * 100_000.0,
                    "adjust": 1.0,
                    "is_st": False,
                    "up_limit": price * 1.1,
                    "down_limit": price * 0.9,
                }
            )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def _seed_store(home: Path) -> Path:
    """Write a fixed local market the snapshot signer can read."""
    from quantide.data.models.calendar import calendar

    calendar.load(CALENDAR, fetch_missing=False)
    sessions = list(calendar.get_trade_dates(dt.date(2023, 9, 1), dt.date(2024, 6, 28)))
    daily = _daily_frame(sessions)
    minute = minute_bars_from_daily(daily, assets=ASSETS, sessions=sessions)
    data = home / "data"
    (data / "bars" / "daily").mkdir(parents=True)
    (data / "bars" / "minute30").mkdir(parents=True)
    shutil.copy2(CALENDAR, data / "calendar.parquet")
    daily.write_parquet(data / "bars" / "daily" / "part-0.parquet")
    minute.write_parquet(data / "bars" / "minute30" / "part-0.parquet")
    pl.DataFrame(
        {
            "asset": list(ASSETS),
            "name": list(ASSETS),
            "list_date": [dt.date(2000, 1, 1)] * len(ASSETS),
            "delist_date": [None] * len(ASSETS),
        },
        schema={
            "asset": pl.Utf8,
            "name": pl.Utf8,
            "list_date": pl.Date,
            "delist_date": pl.Date,
        },
    ).write_parquet(data / "stock_list.parquet")
    return home


def _preset(
    preset_id: str,
    features: tuple[str, ...],
    *,
    params: dict[str, Any] | None = None,
) -> FactorPreset:
    return save_preset(
        preset_id,
        preset_id,
        list(features),
        strategy_id="LightGBM30mStrategy",
        strategy_params=dict(PARAMS if params is None else params),
    )


def _spec(**overrides: Any) -> AblationStudySpec:
    values: dict[str, Any] = {
        "baseline_preset_id": "m30_full",
        "variant_preset_ids": (),
        "start": START,
        "end": END,
        "removed_source_interval": "1d",
    }
    values.update(overrides)
    return AblationStudySpec(**values)


def test_experiment_identity_binds_the_effective_contract(preset_home: Path) -> None:
    baseline = _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    split = ablation_contract.split_source_interval(baseline, "1d")
    variant = ablation_contract.resolve_variant(baseline, None, split)
    strategy_cls = LightGBM30mStrategy

    def identity(top_k: int) -> str:
        config = research_backtest.backtest_config_for_class(
            "LightGBM30mStrategy", strategy_cls, baseline, {**PARAMS, "top_k": top_k}
        )
        contract_hash = ablation_contract.contract_digest(config, strategy_cls)
        payload = ablation_strict.strict_identity_payload(
            _spec(params={**PARAMS, "top_k": top_k}),
            strategy_id="LightGBM30mStrategy",
            baseline_preset=baseline,
            variant_preset=variant,
            split=split,
            snapshot_digest="local-30m:" + "a" * 64,
            contract_hash=contract_hash,
        )
        assert payload["effective_contract_hash"] == contract_hash
        assert "portfolio_id" not in payload
        assert "data_home" not in payload
        assert "generated_at" not in payload
        return ablation_contract.experiment_identity(payload)

    assert identity(2) == identity(2)
    assert identity(2) != identity(4)


def test_strict_configs_hash_changes_with_the_shared_parameters(preset_home: Path) -> None:
    """The reviewed regression: top_k 2 vs 4 must not share an experiment id."""
    baseline = _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    variant = ablation_contract.resolve_variant(
        baseline, None, ablation_contract.split_source_interval(baseline, "1d")
    )

    def contract(top_k: int) -> str:
        spec = _spec(params={**PARAMS, "top_k": top_k})
        _, _, contract_hash = ablation_strict._strict_configs(
            spec, LightGBM30mStrategy, baseline, variant
        )
        return contract_hash

    assert contract(2) == contract(2)
    assert contract(2) != contract(4)
    # A changed pool moves the effective universe as well.
    assert (
        contract(2)
        != ablation_strict._strict_configs(
            _spec(params={**PARAMS, "pool": list(ASSETS[:10])}),
            LightGBM30mStrategy,
            baseline,
            variant,
        )[2]
    )


def test_strict_ablation_removes_only_daily_factors_and_replays_one_snapshot(
    preset_home: Path, tmp_path: Path
) -> None:
    home = _seed_store(tmp_path / "store")
    baseline = _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    db.init(":memory:")
    report = run_ablation(_spec(data_home=str(home)))

    assert report["mode"] == "source_interval_ablation"
    assert report["spec"]["contract"]["status"] == "comparable"
    assert report["spec"]["contract"]["removed_source_interval"] == "1d"
    assert report["spec"]["contract"]["removed_source_intervals"] == ["1d"]
    assert report["spec"]["contract"]["kept_source_intervals"] == ["30m"]

    split = report["feature_diff"]
    assert tuple(split["removed_features"]) == DAILY_FEATURES
    assert tuple(split["kept_features"]) == MINUTE_FEATURES
    assert split["by_interval"]["1d"] == {
        "kept": [],
        "removed": sorted(DAILY_FEATURES),
    }
    assert split["by_interval"]["30m"] == {
        "kept": sorted(MINUTE_FEATURES),
        "removed": [],
    }
    assert split["feature_diff_hash"]

    baseline_run = report["baseline"]
    variant_run = report["variants"][0]
    snapshot = report["data_snapshot"]["digest"]
    assert snapshot.startswith("local-30m:")
    assert baseline_run["data_snapshot"] == variant_run["data_snapshot"] == snapshot
    assert report["baseline"]["preset_hash"] == baseline.compute_hash()

    # Only the declared factor set differs between the two executed configs.
    assert set(baseline_run["features"]) == {*MINUTE_FEATURES, *DAILY_FEATURES}
    assert set(variant_run["features"]) == set(MINUTE_FEATURES)
    assert variant_run["kept_features"] == list(MINUTE_FEATURES)
    assert variant_run["removed_features"] == list(DAILY_FEATURES)

    deltas = variant_run["metric_deltas"]
    for key in ("annual_return", "max_drawdown", "sharpe", "turnover", "total_fees"):
        assert key in deltas
    assert variant_run["annual_excess"] == pytest.approx(
        (variant_run["annual_return"] or 0.0) - (baseline_run["metrics"]["annual_return"] or 0.0)
    )
    assert report["experiment_id"]
    identity = report["identity_payload"]
    assert report["experiment_id"] == ablation_contract.experiment_identity(identity)
    assert (
        identity["effective_contract_hash"] == report["spec"]["contract"]["effective_contract_hash"]
    )
    assert identity["data_snapshot"] == snapshot
    assert set(identity).isdisjoint({"portfolio_id", "data_home", "generated_at"})

    attribution = report["attribution"]
    assert attribution["status"] == "available"
    assert attribution["kind"] == "treeshap"
    assert attribution["model_origin"] == "run_model"
    assert attribution["model_ref"] == {
        "baseline": baseline_run["model_ref"],
        "variant": variant_run["model_ref"],
    }

    # Each run's actual model/slot explanations are attached to the report.
    baseline_attribution = baseline_run["decision_attribution"]
    variant_attribution = variant_run["decision_attribution"]
    assert baseline_attribution["status"] == "available"
    assert variant_attribution["status"] == "available"
    baseline_records = baseline_attribution["records"]
    variant_records = variant_attribution["records"]
    assert baseline_records and variant_records
    expected_baseline = {*MINUTE_FEATURES, *DAILY_FEATURES}
    expected_variant = set(MINUTE_FEATURES)
    for records, expected in (
        (baseline_records, expected_baseline),
        (variant_records, expected_variant),
    ):
        for record in records:
            assert record["explanation_kind"] == "treeshap"
            assert record["model_origin"] == "run_model"
            assert record["model"]["model_ref"] == ""
            assert record["model"]["model_digest"]
            assert {item["raw_feature"] for item in record["features"]} == expected
            contributions = record["raw_contributions"]
            assert (
                abs(record["raw_baseline"] + sum(contributions) - record["raw_prediction"]) <= 1e-9
            )
    assert all(
        item["raw_feature"] not in DAILY_FEATURES
        for record in variant_records
        for item in record["features"]
    )

    for label, expected in (("baseline", expected_baseline), ("variant", expected_variant)):
        coverage = attribution["coverage"][label]
        assert coverage["record_limit"] >= coverage["captured_records"] > 0
        assert coverage["captured_records"] == coverage["attempted_records"]
        assert coverage["failed_records"] == 0
        assert coverage["truncated"] is False
        assert coverage["captured_slots"] == coverage["attempted_slots"] > 0
        # 8 sessions x 8 closed slots, far beyond the 32-slot explanation cache:
        # the collector captures at decision time instead of the last 32 slots.
        assert coverage["captured_slots"] == 64
        assert coverage["captured_records"] == 64 * PARAMS["top_k"]
        aggregated = attribution["features"][label]
        assert {item["feature"] for item in aggregated} == expected
        assert sum(item["share"] for item in aggregated) == pytest.approx(1.0, abs=1e-9)
        digests = set(attribution["model"][label]["digests"])
        assert digests
        assert {
            record["model"]["model_digest"]
            for record in (baseline_records if label == "baseline" else variant_records)
        } <= digests
    assert {item["feature"] for item in attribution["features"]["variant"]}.isdisjoint(
        DAILY_FEATURES
    )
    assert attribution["model"]["baseline"]["digests"]
    assert attribution["model"]["variant"]["digests"]
    assert {
        item["factor_id"] for item in attribution["model"]["variant"]["feature_bindings"]
    } == expected_variant

    # The signal slot and asset are explicit and same-day slots stay separate.
    decisions = attribution["decisions"]["baseline"]
    assert len(decisions) == attribution["coverage"]["baseline"]["captured_slots"]
    assert len({item["slot"] for item in decisions}) == len(decisions)
    first_day = decisions[0]["slot"][:10]
    same_day = [item for item in decisions if item["slot"].startswith(first_day)]
    assert len(same_day) >= 2
    first_slot = same_day[0]["slot"]
    last_slot = same_day[-1]["slot"]
    first_record = next(record for record in baseline_records if record["slot"] == first_slot)
    last_record = next(record for record in baseline_records if record["slot"] == last_slot)
    assert first_record["date"] == last_record["date"] == first_day
    assert first_record["slot"] != last_record["slot"]
    assert first_record["raw_prediction"] != last_record["raw_prediction"]

    # A second complete double-run reproduces the experiment id, snapshot and
    # every captured contribution/prediction.
    repeat = run_ablation(_spec(data_home=str(home)))
    assert repeat["experiment_id"] == report["experiment_id"]
    assert repeat["data_snapshot"] == report["data_snapshot"]
    repeat_records = {
        "baseline": repeat["baseline"]["decision_attribution"]["records"],
        "variant": repeat["variants"][0]["decision_attribution"]["records"],
    }
    for label, records in (("baseline", baseline_records), ("variant", variant_records)):
        replay = repeat_records[label]
        assert [(r["slot"], r["asset"]) for r in replay] == [
            (r["slot"], r["asset"]) for r in records
        ]
        for left, right in zip(records, replay, strict=True):
            assert left["raw_prediction"] == pytest.approx(right["raw_prediction"], abs=1e-12)
            assert left["raw_contributions"] == pytest.approx(right["raw_contributions"], abs=1e-12)

    # The CLI envelope is the persisted/output report: the numbers must survive
    # strict JSON (no NaN, no fabricated model ref, no numpy scalar leakage).
    from quantide.service.research_cli import envelope, envelope_json

    serialized = envelope_json(
        envelope("backtest.run", ok=True, status="OK", exit_code=0, data=report)
    )
    emitted = json.loads(serialized)["data"]
    emitted_records = emitted["baseline"]["decision_attribution"]["records"]
    assert emitted_records
    sample = emitted_records[0]
    assert sample["slot"] and sample["asset"]
    assert sample["raw_prediction"] is not None
    assert sample["raw_contributions"]
    assert sample["model"]["model_ref"] == ""
    assert emitted["attribution"]["status"] == "available"


def test_strict_ablation_rejects_a_saved_variant_that_changes_parameters(
    preset_home: Path,
) -> None:
    _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    changed = {**PARAMS, "top_k": 4}
    _preset("m30_minute_bad", MINUTE_FEATURES, params=changed)

    with pytest.raises(AblationContractError) as error:
        run_ablation(_spec(variant_preset_ids=("m30_minute_bad",), removed_source_interval="1d"))
    assert error.value.code == "not_equivalent_run"


def test_strict_ablation_rejects_a_saved_variant_with_extra_factors(
    preset_home: Path,
) -> None:
    _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    _preset("m30_minute_extra", (*MINUTE_FEATURES, "m30_realized_vol"))

    with pytest.raises(AblationContractError) as error:
        run_ablation(_spec(variant_preset_ids=("m30_minute_extra",)))
    assert error.value.code == "not_equivalent_run"


def test_strict_ablation_rejects_an_empty_variant(preset_home: Path) -> None:
    _preset("m30_full", DAILY_FEATURES)

    with pytest.raises(AblationContractError) as error:
        run_ablation(_spec())
    assert error.value.code == "empty_subset"


def test_strict_ablation_rejects_a_non_daily_removal(preset_home: Path) -> None:
    _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))

    with pytest.raises(AblationContractError) as error:
        run_ablation(_spec(removed_source_interval="30m"))
    assert error.value.code == "unsupported_removed_interval"


def test_strict_ablation_rejects_a_baseline_without_the_declared_interval(
    preset_home: Path,
) -> None:
    _preset("m30_full", MINUTE_FEATURES)

    with pytest.raises(AblationContractError) as error:
        run_ablation(_spec())
    assert error.value.code == "nothing_removed"


def test_strict_contract_detects_pool_top_k_and_training_changes() -> None:
    cls = LightGBM30mStrategy
    base = {**cls.default_config(), "features": list(MINUTE_FEATURES)}
    reference = ablation_contract.strict_contract(base, cls)
    for key, value in (
        ("pool", [*ASSETS[:19], "999999.SZ"]),
        ("top_k", 4),
        ("train_window_bars", 320),
        ("retrain_bars", 20),
        ("min_history_bars", 40),
        ("label_kind", "cs_rank"),
        ("slippage", 0.002),
    ):
        changed = ablation_contract.strict_contract({**base, key: value}, cls)
        conflicts = ablation_contract.contract_conflicts(reference, changed)
        assert f"config.{key}" in conflicts, key


def test_strict_ablation_rejects_a_snapshot_pin_mismatch(tmp_path: Path) -> None:
    home = _seed_store(tmp_path / "store")
    config = {
        **LightGBM30mStrategy.default_config(),
        "pool": list(ASSETS),
        "features": list(MINUTE_FEATURES),
    }
    with pytest.raises(AblationContractError) as error:
        ablation_contract.materialize_signed_market(
            LightGBM30mStrategy,
            config,
            start=START,
            end=END,
            data_home=str(home),
            expected_digest="local-30m:" + "0" * 64,
        )
    assert error.value.code == "snapshot_mismatch"


def test_strict_ablation_rejects_a_saved_variant_that_removes_minute_factors(
    preset_home: Path,
) -> None:
    _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    _preset("m30_daily_only", DAILY_FEATURES)

    with pytest.raises(AblationContractError) as error:
        run_ablation(_spec(variant_preset_ids=("m30_daily_only",)))
    assert error.value.code == "not_equivalent_run"


def test_materialized_snapshot_change_is_refused_before_a_replay(tmp_path: Path) -> None:
    home = _seed_store(tmp_path / "store")
    config = {
        **LightGBM30mStrategy.default_config(),
        "pool": list(ASSETS),
        "features": list(MINUTE_FEATURES),
    }
    snapshot, directory = ablation_contract.materialize_signed_market(
        LightGBM30mStrategy,
        config,
        start=START,
        end=END,
        data_home=str(home),
    )
    try:
        daily = directory / "daily.parquet"
        frame = pl.read_parquet(daily)
        frame.head(frame.height - 1).write_parquet(daily)
        with pytest.raises(AblationContractError) as error:
            ablation_contract.verify_materialized_market(directory, snapshot.digest)
        assert error.value.code == "snapshot_mismatch"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_strict_ablation_rejects_a_non_30m_strategy(preset_home: Path) -> None:
    save_preset(
        "daily_full",
        "daily",
        list(DAILY_FEATURES),
        strategy_id="LightGBM1DStrategy",
    )
    with pytest.raises(AblationContractError) as error:
        run_ablation(
            _spec(
                baseline_preset_id="daily_full",
                removed_source_interval="1d",
                start=dt.date(2024, 1, 2),
                end=dt.date(2024, 3, 1),
            )
        )
    assert error.value.code == "unsupported_strategy"


def test_attribution_is_unavailable_without_inventing_model_refs() -> None:
    payload = ablation_contract.attribution_payload(
        LightGBM30mStrategy, baseline_ref="", variant_ref=""
    )
    assert payload["status"] == "decision_slot_only"
    assert payload["kind"] == "treeshap"
    assert payload["features"] == {"baseline": [], "variant": []}
    assert payload["model_ref"] == {"baseline": "", "variant": ""}
    assert "槽位" in payload["reason"]


def test_metric_deltas_are_variant_minus_baseline() -> None:
    baseline = {
        "metrics": {"annual_return": 0.10, "sharpe": 1.0},
        "turnover": 2.0,
        "total_fees": 100.0,
        "trade_count": 10,
    }
    variant = {
        "metrics": {"annual_return": 0.13, "sharpe": 0.5},
        "turnover": 3.0,
        "total_fees": 150.0,
        "trade_count": 12,
    }
    deltas = ablation_contract.metric_deltas(baseline, variant)
    assert deltas["annual_return"] == pytest.approx(0.03)
    assert deltas["sharpe"] == pytest.approx(-0.5)
    assert deltas["turnover"] == pytest.approx(1.0)
    assert deltas["total_fees"] == pytest.approx(50.0)
    assert deltas["trade_count"] == pytest.approx(2.0)


def test_cli_payload_forwards_the_strict_source_interval_contract(
    preset_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.service import research_cli

    _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    captured: list[Any] = []

    def fake_run_ablation(spec: Any) -> dict[str, Any]:
        captured.append(spec)
        return {"mode": "source_interval_ablation"}

    monkeypatch.setattr(research_backtest, "run_ablation", fake_run_ablation)
    report = research_cli.backtest_run_payload(
        "LightGBM30mStrategy",
        start=START,
        end=END,
        ablation_vs="m30_full",
        remove_source_interval="1d",
        expected_snapshot="local-30m:" + "1" * 64,
        require_datasets=False,
    )

    assert report["mode"] == "source_interval_ablation"
    spec = captured[0]
    assert spec.removed_source_interval == "1d"
    assert spec.expected_snapshot == "local-30m:" + "1" * 64
    assert spec.variant_preset_ids == ()


def test_cli_payload_still_requires_a_variant_for_legacy_ablation(
    preset_home: Path,
) -> None:
    from quantide.service import research_cli

    _preset("m30_full", (*MINUTE_FEATURES, *DAILY_FEATURES))
    with pytest.raises(ValueError, match="ablation-vs"):
        research_cli.backtest_run_payload(
            "LightGBM30mStrategy",
            start=START,
            end=END,
            ablation_vs="m30_full",
            require_datasets=False,
        )


def test_legacy_ablation_path_is_unchanged(
    preset_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_preset("legacy_base", "Base", ["ma20_slope"])
    save_preset("legacy_variant", "Variant", ["ma20_slope", "bias_5"])
    calls: list[Any] = []

    def fake_run(strategy_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["preset"].preset_id)
        return {
            "portfolio_id": kwargs["preset"].preset_id,
            "preset_id": kwargs["preset"].preset_id,
            "features": list(kwargs["preset"].features),
            "metrics": {"annual_return": 0.1, "max_drawdown": -0.1, "sharpe": 1.0, "calmar": 0.5},
            "turnover": 1.0,
            "total_fees": 10.0,
            "equity_curve": [],
            "shap_top_features": [],
        }

    monkeypatch.setattr(research_backtest, "run_single_backtest", fake_run)
    report = run_ablation(
        AblationStudySpec(
            baseline_preset_id="legacy_base",
            variant_preset_ids=("legacy_variant",),
            start=dt.date(2024, 1, 2),
            end=dt.date(2024, 3, 1),
        )
    )
    assert calls == ["legacy_base", "legacy_variant"]
    assert "mode" not in report
    assert report["variants"][0]["annual_excess"] == pytest.approx(0.0)
