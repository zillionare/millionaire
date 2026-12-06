"""AC-6004 slot-attribution collector and strict-report validation.

These are the fast contract tests for the piece that turns decision-time
captures into a report block.  They never run a backtest: records are built to
the exact shape ``explain_slot`` produces, so each guard (missing record, removed
factor in the variant, mismatched binding/interval, non-additive contributions,
explicit cap) is exercised directly.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from quantide.service.ablation_contract import attribution_payload
from quantide.service.decision_attribution import (
    AVAILABLE,
    PARTIAL,
    UNAVAILABLE,
    _Sink,
    capture_decision,
    collect_decision_attribution,
)
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

KEPT = ("m30_open_return", "m30_volume_ratio")
REMOVED = ("ma20_slope", "bias_5")
KEPT_INTERVALS = {name: "30m" for name in KEPT}
REMOVED_INTERVALS = {name: "1d" for name in REMOVED}


def _binding(factor: str, interval: str) -> dict[str, str]:
    suffix = "" if interval == "30m" else "_d1"
    return {
        "factor_id": factor,
        "source_interval": interval,
        "input_column": f"{factor}{suffix}",
        "model_column": f"{factor}{suffix}_z",
    }


def _record(
    slot: str = "2024-05-06T10:00:00",
    asset: str = "000000.SZ",
    *,
    factors: tuple[str, ...] = (*KEPT, *REMOVED),
    intervals: dict[str, str] | None = None,
    prediction: float = 0.25,
    contributions: list[float] | None = None,
    digest: str = "a" * 64,
) -> dict[str, Any]:
    intervals = intervals or {**KEPT_INTERVALS, **REMOVED_INTERVALS}
    if contributions is not None:
        values = contributions
    else:
        # Distinct per-factor values so a swapped/misaligned row is observable.
        weights = [1.0 + 0.5 * index for index in range(len(factors))]
        total = sum(weights)
        values = [prediction * weight / total for weight in weights]
    return {
        "asset": asset,
        "date": slot[:10],
        "slot": slot,
        "engine": "LightGBM",
        "explanation_kind": "treeshap",
        "model_origin": "run_model",
        "model_ref": "",
        "score": prediction,
        "baseline": 0.0,
        "raw_prediction": prediction,
        "raw_baseline": 0.0,
        "raw_contributions": values,
        "rank": 1,
        "cross_section": 20,
        "model": {
            "engine": "LightGBM",
            "origin": "run_model",
            "model_ref": "",
            "model_digest": digest,
            "feature_bindings": [_binding(name, intervals[name]) for name in factors],
        },
        "features": [
            {
                "name": _binding(name, intervals[name])["model_column"],
                "raw_feature": name,
                "input_column": _binding(name, intervals[name])["input_column"],
                "source_interval": intervals[name],
                "value": 1.0,
                "z": 0.5,
                "raw_contribution": value,
                "total": value,
            }
            for name, value in zip(factors, values, strict=True)
        ],
    }


def _sink(records: list[dict[str, Any]], **kwargs: Any) -> _Sink:
    sink = _Sink(record_limit=kwargs.pop("record_limit", 100))
    for record in records:
        sink.add(record)
    return sink


def _payload(records: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    return _sink(records, **kwargs).payload()


def _report(
    baseline: list[dict[str, Any]] | None,
    variant: list[dict[str, Any]] | None,
    **overrides: Any,
) -> dict[str, Any]:
    return attribution_payload(
        LightGBM30mStrategy,
        baseline_ref="",
        variant_ref="",
        baseline_slots=_payload(baseline) if baseline is not None else None,
        variant_slots=_payload(variant) if variant is not None else None,
        kept_features=KEPT,
        removed_features=REMOVED,
        kept_intervals=KEPT_INTERVALS,
        removed_intervals=REMOVED_INTERVALS,
        **overrides,
    )


def _variant_records(count: int = 2) -> list[dict[str, Any]]:
    return [_record(slot=f"2024-05-06T{10 + index}:00:00", factors=KEPT) for index in range(count)]


def test_available_report_keeps_slot_and_asset_and_aggregates_by_factor() -> None:
    baseline = [
        _record(slot="2024-05-06T10:00:00", asset="000000.SZ", prediction=0.2),
        _record(slot="2024-05-06T10:30:00", asset="000001.SZ", prediction=0.3),
    ]
    variant = [
        _record(slot="2024-05-06T10:00:00", asset="000000.SZ", factors=KEPT, prediction=0.1),
        _record(slot="2024-05-06T10:30:00", asset="000001.SZ", factors=KEPT, prediction=0.2),
    ]
    report = _report(baseline, variant)
    assert report["status"] == AVAILABLE
    assert report["reason"] == ""
    assert report["kind"] == "treeshap"
    assert report["model_origin"] == "run_model"
    assert report["decisions"]["baseline"] == [
        {"slot": "2024-05-06T10:00:00", "assets": ["000000.SZ"]},
        {"slot": "2024-05-06T10:30:00", "assets": ["000001.SZ"]},
    ]
    assert {item["feature"] for item in report["features"]["baseline"]} == {*KEPT, *REMOVED}
    assert {item["feature"] for item in report["features"]["variant"]} == set(KEPT)
    assert {item["feature"] for item in report["features"]["variant"]}.isdisjoint(REMOVED)
    assert sum(item["share"] for item in report["features"]["variant"]) == pytest.approx(1.0)
    assert report["model"]["variant"]["digests"] == ["a" * 64]


def test_same_day_slots_are_not_collapsed() -> None:
    slots = ["2024-05-06T10:00:00", "2024-05-06T10:30:00", "2024-05-06T11:00:00"]
    baseline = [_record(slot=slot, prediction=0.1 * index) for index, slot in enumerate(slots)]
    variant = [
        _record(slot=slot, factors=KEPT, prediction=0.1 * index) for index, slot in enumerate(slots)
    ]
    report = _report(baseline, variant)
    assert [item["slot"] for item in report["decisions"]["baseline"]] == slots
    assert len({item["slot"] for item in report["decisions"]["variant"]}) == len(slots)


def test_removed_factor_in_the_variant_makes_the_block_unavailable() -> None:
    baseline = [_record()]
    variant = [_record(factors=(*KEPT, "bias_5"))]
    report = _report(baseline, variant)
    assert report["status"] == "unavailable"
    assert "已删除因子" in report["reason"]
    assert report["features"]["variant"] == []
    assert report["features"]["baseline"]
    assert report["sides"]["baseline"]["status"] == "available"
    assert report["sides"]["variant"]["status"] == "unavailable"


def test_missing_capture_is_unavailable_not_an_empty_success() -> None:
    report = _report([_record()], None)
    assert report["status"] == "unavailable"
    assert "未捕获" in report["reason"]


def test_missing_model_digest_is_unavailable() -> None:
    record = _record()
    record["model"]["model_digest"] = ""
    report = _report([record], _variant_records())
    assert report["status"] == "unavailable"
    assert "摘要" in report["reason"]


def test_non_additive_contributions_are_unavailable() -> None:
    record = _record(prediction=0.5, contributions=[0.1] * 4)
    report = _report([record], _variant_records())
    assert report["status"] == "unavailable"
    assert "不可加" in report["reason"]


def test_binding_source_interval_must_match_the_contract() -> None:
    record = _record(intervals={**KEPT_INTERVALS, "ma20_slope": "30m", "bias_5": "1d"})
    report = _report([record], _variant_records())
    assert report["status"] == "unavailable"
    assert "来源与合同不一致" in report["reason"]


def test_binding_must_cover_every_declared_factor() -> None:
    record = _record(factors=("m30_open_return", "m30_volume_ratio", "ma20_slope"))
    record["raw_contributions"] = [0.1, 0.1, 0.1]
    report = _report([record], _variant_records())
    assert report["status"] == "unavailable"
    assert "模型绑定与合同不一致" in report["reason"]


def test_slot_or_asset_must_be_explicit() -> None:
    record = _record()
    record["slot"] = ""
    report = _report([record], _variant_records())
    assert report["status"] == "unavailable"
    assert "缺少明确槽位或资产" in report["reason"]


def test_capture_cap_is_reported_as_partial_coverage() -> None:
    records = [_record(slot=f"2024-05-06T{10 + index}:00:00") for index in range(5)]
    sink = _Sink(record_limit=2)
    for record in records:
        sink.add(record)
    payload = sink.payload()
    assert payload["status"] == PARTIAL
    assert payload["coverage"]["record_limit"] == 2
    assert payload["coverage"]["captured_records"] == 2
    assert payload["coverage"]["dropped_records"] == 3
    assert payload["coverage"]["truncated"] is True


def test_failed_slot_is_unavailable_and_lists_the_reason() -> None:
    sink = _Sink(record_limit=10)
    sink.add(_record())
    sink.fail("2024-05-06T10:30:00", "000001.SZ", "duplicate_asset")
    payload = sink.payload()
    assert payload["status"] == UNAVAILABLE
    assert payload["coverage"]["failed_records"] == 1
    assert payload["coverage"]["failure_reasons"] == ["duplicate_asset"]
    assert "duplicate_asset" in payload["reason"]


def test_binding_change_within_one_run_is_unavailable() -> None:
    first = _record(slot="2024-05-06T10:00:00", digest="a" * 64)
    second = _record(slot="2024-05-06T10:30:00", digest="b" * 64)
    second["model"]["feature_bindings"] = second["model"]["feature_bindings"][:2]
    second["features"] = second["features"][:2]
    second["raw_contributions"] = second["raw_contributions"][:2]
    payload = _payload([first, second])
    assert payload["status"] == UNAVAILABLE
    assert "特征绑定发生变化" in payload["reason"]
    assert payload["records"] == []


def test_no_decision_is_unavailable() -> None:
    payload = _Sink(record_limit=10).payload()
    assert payload["status"] == UNAVAILABLE
    assert payload["reason"] == "no_decisions"


def test_capture_decision_is_a_noop_without_a_sink() -> None:
    class _Model:
        pass

    capture_decision(_Model(), object(), "2024-05-06T10:00:00", ["000000.SZ"])


def test_capture_decision_refuses_an_unusable_model_into_the_sink() -> None:
    class _Model:
        ready = False
        feature_ids = ()

    with collect_decision_attribution(record_limit=4) as sink:
        capture_decision(_Model(), object(), "2024-05-06T10:00:00", ["000000.SZ", "000000.SZ"])
    payload = sink.payload()
    assert payload["status"] == UNAVAILABLE
    assert payload["coverage"]["attempted_records"] == 1
    assert payload["coverage"]["failed_records"] == 1
    assert payload["coverage"]["failure_reasons"] == ["model_not_trained"]


def test_report_marks_a_capped_run_partial_and_keeps_valid_numbers() -> None:
    sink = _Sink(record_limit=1)
    sink.add(_record(slot="2024-05-06T10:00:00"))
    sink.add(_record(slot="2024-05-06T10:30:00"))
    report = attribution_payload(
        LightGBM30mStrategy,
        baseline_ref="",
        variant_ref="",
        baseline_slots=sink.payload(),
        variant_slots=_payload(_variant_records()),
        kept_features=KEPT,
        removed_features=REMOVED,
        kept_intervals=KEPT_INTERVALS,
        removed_intervals=REMOVED_INTERVALS,
    )
    assert report["status"] == "partial"
    assert "上限" in report["reason"]
    assert report["coverage"]["baseline"]["truncated"] is True
    assert report["features"]["baseline"]
    assert report["features"]["variant"]


def test_missing_numeric_evidence_is_unavailable() -> None:
    for field in ("raw_prediction", "raw_baseline", "raw_contributions"):
        records = _variant_records()
        records[0].pop(field)
        report = _report([_record()], records)
        assert report["status"] == "unavailable", field
        assert report["features"]["variant"] == [], field
        assert report["features"]["baseline"], field
        assert report["coverage"]["variant"], field
        assert report["reason"], field


def test_non_finite_numeric_evidence_is_unavailable() -> None:
    for field in ("raw_prediction", "raw_baseline", "score"):
        records = _variant_records()
        records[0][field] = float("nan")
        report = _report([_record()], records)
        assert report["status"] == "unavailable", field
        assert report["features"]["variant"] == [], field
    records = _variant_records()
    records[0]["raw_contributions"][1] = float("inf")
    report = _report([_record()], records)
    assert report["status"] == "unavailable"


def test_boolean_or_string_numeric_evidence_is_unavailable() -> None:
    for bad in (True, "0.1", None):
        records = _variant_records()
        records[0]["raw_prediction"] = bad
        report = _report([_record()], records)
        assert report["status"] == "unavailable", bad
    records = _variant_records()
    records[0]["raw_contributions"][0] = True
    report = _report([_record()], records)
    assert report["status"] == "unavailable"


def test_swapped_feature_contribution_rows_are_unavailable() -> None:
    """Moving a value between factor rows must not just reattribute the metric."""
    records = _variant_records()
    first, second = records[0]["features"][0], records[0]["features"][1]
    first["raw_contribution"], second["raw_contribution"] = (
        second["raw_contribution"],
        first["raw_contribution"],
    )
    first["total"], second["total"] = second["total"], first["total"]
    report = _report([_record()], records)
    assert report["status"] == "unavailable"
    assert report["features"]["variant"] == []
    assert report["sides"]["variant"]["status"] == "unavailable"
    # The healthy baseline side keeps its verified facts and numbers.
    assert report["sides"]["baseline"]["status"] == "available"
    assert report["features"]["baseline"]
    assert report["model"]["baseline"]["digests"] == ["a" * 64]
    assert report["coverage"]["variant"]


def test_feature_rows_must_match_the_bound_columns_and_order() -> None:
    records = _variant_records()
    records[0]["features"][0]["name"] = "not_a_bound_column_z"
    report = _report([_record()], records)
    assert report["status"] == "unavailable"

    records = _variant_records()
    records[0]["features"][0]["source_interval"] = "1d"
    report = _report([_record()], records)
    assert report["status"] == "unavailable"

    records = _variant_records()
    records[0]["features"].reverse()
    report = _report([_record()], records)
    assert report["status"] == "unavailable"


def test_feature_total_must_match_the_raw_contribution() -> None:
    records = _variant_records()
    records[0]["features"][0]["total"] = records[0]["features"][0]["total"] + 0.5
    report = _report([_record()], records)
    assert report["status"] == "unavailable"


def test_raw_contribution_vector_must_match_feature_rows() -> None:
    records = _variant_records()
    records[0]["raw_contributions"][0] = records[0]["raw_contributions"][0] + 0.5
    report = _report([_record()], records)
    assert report["status"] == "unavailable"


def test_corrupt_side_is_isolated_in_run_blocks_too() -> None:
    """A bad variant must not keep leaking records via variants[*].decision_attribution."""
    from types import SimpleNamespace

    from quantide.service import ablation_strict
    from quantide.service.ablation_contract import FeatureSplit

    split = FeatureSplit(
        kept=KEPT,
        removed=REMOVED,
        kept_intervals=dict(KEPT_INTERVALS),
        removed_intervals=dict(REMOVED_INTERVALS),
        by_interval={},
        diff_hash="d" * 64,
    )
    corrupt = _variant_records()
    corrupt[0]["raw_prediction"] = float("nan")
    run = SimpleNamespace(
        split=split,
        baseline_attribution=_payload([_record()]),
        variant_attribution=_payload(corrupt),
    )
    baseline_capture, variant_capture = ablation_strict._sanitized_captures(run)
    assert baseline_capture["status"] == AVAILABLE
    assert baseline_capture["records"]
    assert variant_capture["status"] == UNAVAILABLE
    assert variant_capture["records"] == []
    assert variant_capture["reason"]
    assert variant_capture["coverage"]["captured_records"] > 0

    # The sanitized block is what actually lands in the run report.
    report_run = SimpleNamespace(
        baseline={
            "metrics": {},
            "portfolio_id": "b",
            "turnover": 0.0,
            "total_fees": 0.0,
            "equity_curve": [],
            "features": list((*KEPT, *REMOVED)),
            "shap_top_features": [],
            "model_ref": "",
        },
        variant={
            "metrics": {},
            "portfolio_id": "v",
            "turnover": 0.0,
            "total_fees": 0.0,
            "equity_curve": [],
            "features": list(KEPT),
            "shap_top_features": [],
            "model_ref": "",
        },
        split=split,
        variant_preset=SimpleNamespace(compute_hash=lambda: "h"),
        snapshot=SimpleNamespace(digest="snap"),
    )
    spec = SimpleNamespace(removed_source_interval="1d")
    variant_block = ablation_strict._variant_report(spec, report_run, variant_capture)
    assert variant_block["decision_attribution"]["records"] == []
    assert variant_block["decision_attribution"]["status"] == UNAVAILABLE
    assert variant_block["decision_attribution"]["reason"]

    report = _report([_record()], corrupt)
    assert report["status"] == "unavailable"
    assert report["features"]["variant"] == []


def test_capture_stops_explaining_once_the_record_cap_is_reached(monkeypatch) -> None:
    """A full budget must skip later requests before the expensive explanation."""
    import quantide.service.decision_attribution as module

    calls: list[tuple[str, str]] = []

    def fake_explain(model, cross_section, asset, *, slot):
        calls.append((slot.isoformat(), asset))
        if len(calls) > 1:
            raise module.ExplanationUnavailable("slot_mismatch", "second slot is not explainable")
        return _record(slot=slot.isoformat(), asset=asset)

    monkeypatch.setattr(module, "explain_slot", fake_explain)
    with collect_decision_attribution(record_limit=1) as sink:
        capture_decision(object(), object(), dt.datetime(2024, 5, 6, 10, 0), ["000000.SZ"])
        capture_decision(object(), object(), dt.datetime(2024, 5, 6, 10, 30), ["000001.SZ"])
    payload = sink.payload()
    assert len(calls) == 1
    assert payload["status"] == PARTIAL
    assert payload["coverage"]["captured_records"] == 1
    assert payload["coverage"]["attempted_records"] == 1
    assert payload["coverage"]["skipped_records"] == 1
    assert payload["coverage"]["dropped_records"] == 0
    assert payload["coverage"]["failed_records"] == 0
    assert payload["coverage"]["attempted_slots"] == 1
    assert payload["coverage"]["skipped_slots"] == 1
    assert payload["coverage"]["truncated"] is True
    assert [record["asset"] for record in payload["records"]] == ["000000.SZ"]


def test_capture_skips_the_rest_of_a_slot_after_the_cap(monkeypatch) -> None:
    import quantide.service.decision_attribution as module

    calls: list[str] = []

    def fake_explain(model, cross_section, asset, *, slot):
        calls.append(asset)
        return _record(slot=slot.isoformat(), asset=asset)

    monkeypatch.setattr(module, "explain_slot", fake_explain)
    with collect_decision_attribution(record_limit=1) as sink:
        capture_decision(
            object(), object(), dt.datetime(2024, 5, 6, 10, 0), ["000000.SZ", "000001.SZ"]
        )
    payload = sink.payload()
    assert calls == ["000000.SZ"]
    assert payload["status"] == PARTIAL
    assert payload["coverage"]["skipped_records"] == 1
    assert payload["coverage"]["attempted_slots"] == 1
    assert payload["coverage"]["captured_slots"] == 1


def test_duplicate_capture_requests_do_not_pollute_the_counts(monkeypatch) -> None:
    import quantide.service.decision_attribution as module

    calls: list[str] = []

    def fake_explain(model, cross_section, asset, *, slot):
        calls.append(asset)
        return _record(slot=slot.isoformat(), asset=asset)

    monkeypatch.setattr(module, "explain_slot", fake_explain)
    slot = dt.datetime(2024, 5, 6, 10, 0)
    with collect_decision_attribution(record_limit=2) as sink:
        capture_decision(object(), object(), slot, ["000000.SZ"])
        capture_decision(object(), object(), slot, ["000000.SZ"])
    payload = sink.payload()
    assert calls == ["000000.SZ"]
    assert payload["status"] == AVAILABLE
    assert payload["coverage"]["attempted_records"] == 1
    assert payload["coverage"]["skipped_records"] == 0

    # A duplicate of an already captured key stays free even after the cap.
    with collect_decision_attribution(record_limit=1) as sink:
        capture_decision(object(), object(), slot, ["000000.SZ"])
        capture_decision(object(), object(), slot, ["000000.SZ"])
        capture_decision(object(), object(), dt.datetime(2024, 5, 6, 10, 30), ["000001.SZ"])
    payload = sink.payload()
    assert payload["coverage"]["skipped_records"] == 1
    assert payload["coverage"]["captured_records"] == 1


def test_repeated_skipped_request_is_counted_once(monkeypatch) -> None:
    """Resubmitting the same never-captured, over-budget key skips once."""
    import quantide.service.decision_attribution as module

    calls: list[tuple[str, str]] = []

    def fake_explain(model, cross_section, asset, *, slot):
        calls.append((slot.isoformat(), asset))
        return _record(slot=slot.isoformat(), asset=asset)

    monkeypatch.setattr(module, "explain_slot", fake_explain)
    first = dt.datetime(2024, 5, 6, 10, 0)
    over = dt.datetime(2024, 5, 6, 10, 30)
    with collect_decision_attribution(record_limit=1) as sink:
        capture_decision(object(), object(), first, ["000000.SZ"])
        capture_decision(object(), object(), over, ["000001.SZ"])
        capture_decision(object(), object(), over, ["000001.SZ"])
        capture_decision(object(), object(), over, ["000001.SZ"])
    payload = sink.payload()
    assert calls == [(first.isoformat(), "000000.SZ")]
    assert payload["status"] == PARTIAL
    assert payload["coverage"]["captured_records"] == 1
    assert payload["coverage"]["skipped_records"] == 1
    assert payload["coverage"]["skipped_slots"] == 1
    assert payload["coverage"]["attempted_records"] == 1
    assert payload["coverage"]["failed_records"] == 0


def test_skipped_counts_are_unique_per_slot_and_asset(monkeypatch) -> None:
    """Same slot/different asset and different slot/same asset still each count."""
    import quantide.service.decision_attribution as module

    calls: list[str] = []

    def fake_explain(model, cross_section, asset, *, slot):
        calls.append(asset)
        return _record(slot=slot.isoformat(), asset=asset)

    monkeypatch.setattr(module, "explain_slot", fake_explain)
    first = dt.datetime(2024, 5, 6, 10, 0)
    slot_b = dt.datetime(2024, 5, 6, 10, 30)
    slot_c = dt.datetime(2024, 5, 6, 11, 0)
    with collect_decision_attribution(record_limit=1) as sink:
        capture_decision(object(), object(), first, ["000000.SZ"])
        capture_decision(object(), object(), slot_b, ["000001.SZ"])
        capture_decision(object(), object(), slot_b, ["000002.SZ"])
        capture_decision(object(), object(), slot_c, ["000001.SZ"])
        # Repeat every skipped request; none should add to the count.
        capture_decision(object(), object(), slot_b, ["000001.SZ", "000002.SZ"])
        capture_decision(object(), object(), slot_c, ["000001.SZ"])
    payload = sink.payload()
    assert calls == ["000000.SZ"]
    assert payload["coverage"]["skipped_records"] == 3
    assert payload["coverage"]["skipped_slots"] == 2
    assert payload["coverage"]["skipped_first_slot"] == slot_b.isoformat()
    assert payload["coverage"]["skipped_last_slot"] == slot_c.isoformat()


def test_failure_within_the_cap_still_invalidates_the_side(monkeypatch) -> None:
    import quantide.service.decision_attribution as module

    calls: list[str] = []

    def fake_explain(model, cross_section, asset, *, slot):
        calls.append(asset)
        raise module.ExplanationUnavailable("duplicate_asset", "ambiguous asset row")

    monkeypatch.setattr(module, "explain_slot", fake_explain)
    with collect_decision_attribution(record_limit=4) as sink:
        capture_decision(object(), object(), dt.datetime(2024, 5, 6, 10, 0), ["000000.SZ"])
    payload = sink.payload()
    assert len(calls) == 1
    assert payload["status"] == UNAVAILABLE
    assert payload["coverage"]["failed_records"] == 1
    assert payload["coverage"]["skipped_records"] == 0


def test_legacy_no_slot_path_still_reports_decision_slot_only() -> None:
    payload = attribution_payload(LightGBM30mStrategy, baseline_ref="", variant_ref="")
    assert payload["status"] == "decision_slot_only"
    assert payload["features"] == {"baseline": [], "variant": []}
