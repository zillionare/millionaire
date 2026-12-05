"""Strict comparable ablation: baseline minus one declared source interval.

The contract is opt-in at the research-ablation boundary.  It refuses to call
two runs comparable unless *all* of the following hold:

* the variant removes exactly every baseline factor whose declared source
  interval is the one interval named by the caller;
* at least one factor is removed and at least one factor is kept (an empty
  variant never falls back to the strategy's default feature set);
* the canonical effective configuration is identical apart from ``features``
  (pool, ``top_k``, training windows, label kind, fees, seed and execution
  mode included);
* both runs replay one content-hashed, materialised market snapshot.

Nothing here changes the legacy ``run_ablation`` behaviour: the strict path is
entered only when a source interval is declared.
"""

from __future__ import annotations

import datetime as dt
import math
import shutil
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from quantide.audit.models import canonical_hash
from quantide.factors.registry import cross_interval_alignment_rule, factor_intervals_map
from quantide.service.factor_presets import FactorPreset, validate_preset

#: First slice: only a 30m strategy removing its ``1d`` source factors.
SUPPORTED_STRATEGY_INTERVAL = "30m"
SUPPORTED_REMOVED_INTERVAL = "1d"
#: Serialises the in-process singleton swap used by the two snapshot replays.
#: It is NOT process isolation: a long-lived server must run the strict path in
#: a worker subprocess (the Web admission rejects it until that wiring lands).
MARKET_LOCK = threading.RLock()


class AblationContractError(ValueError):
    """One structured rejection; ``code`` is stable for callers and reports."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class FeatureSplit:
    """The declared removal: kept factors, removed factors and their sources."""

    kept: tuple[str, ...]
    removed: tuple[str, ...]
    kept_intervals: dict[str, str]
    removed_intervals: dict[str, str]
    by_interval: dict[str, dict[str, list[str]]]
    diff_hash: str

    def payload(self) -> dict[str, Any]:
        return {
            "kept_features": list(self.kept),
            "removed_features": list(self.removed),
            "kept_intervals": dict(sorted(self.kept_intervals.items())),
            "removed_intervals": dict(sorted(self.removed_intervals.items())),
            "by_interval": self.by_interval,
            "feature_diff_hash": self.diff_hash,
        }


def _intervals(preset: FactorPreset) -> dict[str, str]:
    declared = dict(preset.feature_intervals or {})
    if all(feature in declared for feature in preset.features):
        return {feature: declared[feature] for feature in preset.features}
    return factor_intervals_map(preset.features)


def split_source_interval(baseline: FactorPreset, removed_interval: str) -> FeatureSplit:
    """Split baseline factors by the declared source interval, rejecting empties."""
    interval = str(removed_interval or "").strip()
    if interval != SUPPORTED_REMOVED_INTERVAL:
        raise AblationContractError(
            "unsupported_removed_interval",
            f"本切片只接受移除 {SUPPORTED_REMOVED_INTERVAL} 源周期；收到 {interval or '<空>'}",
        )
    features = tuple(baseline.features)
    if not features:
        raise AblationContractError("empty_subset", "Baseline 必须声明至少一个因子")
    intervals = _intervals(baseline)
    removed = tuple(feature for feature in features if intervals[feature] == interval)
    if not removed:
        raise AblationContractError("nothing_removed", f"Baseline 没有来源周期 {interval} 的因子")
    kept = tuple(feature for feature in features if intervals[feature] != interval)
    if not kept:
        raise AblationContractError("empty_subset", "移除后 Variant 因子为空，不能回退默认因子集")
    by_interval = {
        name: {
            "kept": sorted(feature for feature in kept if intervals[feature] == name),
            "removed": sorted(feature for feature in removed if intervals[feature] == name),
        }
        for name in sorted(set(intervals.values()))
    }
    diff_hash = canonical_hash(
        {
            "kept_features": list(kept),
            "removed_features": list(removed),
            "by_interval": by_interval,
        }
    )
    return FeatureSplit(
        kept=kept,
        removed=removed,
        kept_intervals={feature: intervals[feature] for feature in kept},
        removed_intervals={feature: intervals[feature] for feature in removed},
        by_interval=by_interval,
        diff_hash=diff_hash,
    )


def derive_variant(baseline: FactorPreset, split: FeatureSplit) -> FactorPreset:
    """Build the minute-only variant in memory; nothing is written to disk."""
    alignment = cross_interval_alignment_rule(baseline.bar_interval, split.kept_intervals)
    suffix = f"_minus_{SUPPORTED_REMOVED_INTERVAL}"
    preset_id = f"{baseline.preset_id[: 64 - len(suffix)]}{suffix}"
    derived = replace(
        baseline,
        preset_id=preset_id,
        features=split.kept,
        feature_intervals=dict(split.kept_intervals),
        alignment_rule=alignment,
        preset_hash="",
    )
    return validate_preset(derived)


def resolve_variant(
    baseline: FactorPreset, variant: FactorPreset | None, split: FeatureSplit
) -> FactorPreset:
    """Use a saved variant only when it is exactly baseline minus the split."""
    if variant is None:
        return derive_variant(baseline, split)
    if variant.strategy_id != baseline.strategy_id:
        raise AblationContractError("not_equivalent_run", "Variant 与 Baseline 绑定了不同策略")
    if variant.bar_interval != baseline.bar_interval:
        raise AblationContractError("not_equivalent_run", "Variant 与 Baseline 周期不同")
    if variant.label_kind != baseline.label_kind:
        raise AblationContractError("not_equivalent_run", "Variant 与 Baseline 的 label_kind 不同")
    if variant.strategy_params != baseline.strategy_params:
        raise AblationContractError(
            "not_equivalent_run", "Variant 与 Baseline 的策略参数不同（只允许移除声明因子）"
        )
    if tuple(variant.features) != split.kept:
        raise AblationContractError(
            "not_equivalent_run", "Variant 因子必须恰好是 Baseline 去掉声明源周期后的子集"
        )
    if dict(variant.feature_intervals) != split.kept_intervals:
        raise AblationContractError("not_equivalent_run", "Variant 因子来源周期摘要不一致")
    return variant


def strict_contract(config: Mapping[str, Any], strategy_cls: Any = None) -> dict[str, Any]:
    """Canonical values that must match; ``features`` is the only allowed variable."""
    from quantide.service.research_backtest import _effective_contract

    values = dict(_effective_contract(dict(config), strategy_cls))
    flat: dict[str, Any] = {
        f"config.{key}": value for key, value in config.items() if key != "features"
    }
    flat.update(values)
    return flat


def contract_conflicts(baseline: Mapping[str, Any], variant: Mapping[str, Any]) -> list[str]:
    return [
        key for key in sorted(set(baseline) | set(variant)) if baseline.get(key) != variant.get(key)
    ]


def contract_digest(config: Mapping[str, Any], strategy_cls: Any = None) -> str:
    """Content hash of the canonical effective contract used for one run."""
    return canonical_hash(strict_contract(config, strategy_cls))


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


_METRIC_KEYS: tuple[str, ...] = (
    "annual_return",
    "total_returns",
    "max_drawdown",
    "sharpe",
    "sortino",
    "calmar",
    "alpha",
    "beta",
    "information_ratio",
    "turnover",
    "total_fees",
    "trade_count",
)


def _metric_value(payload: Mapping[str, Any], key: str) -> Any:
    if payload.get(key) is not None:
        return payload[key]
    return (payload.get("metrics") or {}).get(key)


def metric_deltas(baseline: Mapping[str, Any], variant: Mapping[str, Any]) -> dict[str, Any]:
    """Return variant-minus-baseline for each metric, ``None`` when absent."""
    deltas: dict[str, Any] = {}
    for key in _METRIC_KEYS:
        left = _number(_metric_value(baseline, key))
        right = _number(_metric_value(variant, key))
        deltas[key] = None if left is None or right is None else right - left
    return deltas


def experiment_identity(payload: Mapping[str, Any]) -> str:
    return canonical_hash(dict(payload))


def _finite_number(value: Any) -> float | None:
    """Return a real finite number, never a bool/string/NaN/inf stand-in."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _aggregate_slot_features(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Mean absolute *raw* TreeSHAP per factor across validated slot records.

    ``mean_abs_shap`` and ``share`` are both derived from the same raw
    contribution vector, so the displayed share is a checkable ratio of the
    reported numbers instead of an arbitrary normalized ``total``.
    """
    totals: dict[str, float] = {}
    sources: dict[str, str] = {}
    columns: dict[str, str] = {}
    for record in records:
        for item in record.get("features") or []:
            name = str(item.get("raw_feature") or "")
            value = _finite_number(item.get("raw_contribution"))
            if not name or value is None:
                continue
            totals[name] = totals.get(name, 0.0) + abs(value)
            sources[name] = str(item.get("source_interval") or "")
            columns[name] = str(item.get("name") or "")
    count = len(records)
    overall = sum(totals.values())
    return [
        {
            "feature": name,
            "name": name,
            "model_column": columns[name],
            "source_interval": sources[name],
            "mean_abs_shap": round(total / count, 12) if count else 0.0,
            "share": round(total / overall, 12) if overall else 0.0,
        }
        for name, total in sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    ]


def _slot_summary(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    existing = payload.get("decisions")
    if isinstance(existing, list):
        return list(existing)
    grouped: dict[str, set[str]] = {}
    for record in payload.get("records") or []:
        slot = str(record.get("slot") or "")
        asset = str(record.get("asset") or "")
        if slot and asset:
            grouped.setdefault(slot, set()).add(asset)
    return [{"slot": slot, "assets": sorted(assets)} for slot, assets in sorted(grouped.items())]


def _bound_interval_reason(
    bound: Mapping[str, Mapping[str, Any]],
    expected_intervals: Mapping[str, str],
    label: str,
) -> str:
    for factor, item in bound.items():
        declared = str(expected_intervals.get(factor) or "")
        if str(item.get("source_interval") or "") != declared:
            return f"{label} 因子来源与合同不一致: {factor}"
    return ""


def _record_model_reason(
    record: Mapping[str, Any],
    *,
    expected_factors: set[str],
    expected_intervals: Mapping[str, str],
    removed_factors: set[str],
    label: str,
) -> str:
    """Check one record's model identity and feature binding; ``""`` when valid."""
    model = record.get("model") or {}
    if not str(model.get("model_digest") or ""):
        return f"{label} 模型缺少可核对摘要"
    if str(model.get("model_ref") or "ok") != "ok":
        return f"{label} 模型引用被伪造"
    bound = {str(item.get("factor_id") or ""): item for item in model.get("feature_bindings") or []}
    removed_present = sorted(set(bound) & removed_factors)
    if removed_present:
        return f"{label} 出现已删除因子的贡献: {', '.join(removed_present)}"
    if set(bound) != expected_factors:
        return f"{label} 模型绑定与合同不一致: {_factor_diff(bound, expected_factors)}"
    return _bound_interval_reason(bound, expected_intervals, label)


def _row_identity_reason(
    item: Mapping[str, Any], binding: Mapping[str, Any], label: str
) -> tuple[str, str]:
    factor = str(item.get("raw_feature") or "")
    if factor != str(binding.get("factor_id") or ""):
        return f"{label} 因子行顺序或原始 ID 与模型绑定不一致: {factor or '<空>'}", factor
    if str(item.get("source_interval") or "") != str(binding.get("source_interval") or ""):
        return f"{label} 因子行来源与模型绑定不一致: {factor}", factor
    if str(item.get("name") or "") != str(binding.get("model_column") or ""):
        return f"{label} 因子行模型列与模型绑定不一致: {factor}", factor
    if str(item.get("input_column") or "") != str(binding.get("input_column") or ""):
        return f"{label} 因子行输入列与模型绑定不一致: {factor}", factor
    return "", factor


def _row_scale_reason(
    item: Mapping[str, Any], raw_value: float, factor: str, label: str
) -> tuple[str, float | None]:
    raw = _finite_number(item.get("raw_contribution"))
    total = _finite_number(item.get("total"))
    if raw is None or total is None:
        return f"{label} 因子贡献不是有限数值: {factor}", None
    if abs(raw - raw_value) > 1e-9:
        return f"{label} 因子贡献与原始贡献向量不一致: {factor}", None
    if raw == 0.0:
        if total != 0.0:
            return f"{label} 因子归一化贡献与零原始贡献不一致: {factor}", None
        return "", None
    if total == 0.0:
        return f"{label} 因子归一化贡献为零但原始贡献非零: {factor}", None
    candidate = raw / total
    if candidate <= 0:
        return f"{label} 因子归一化口径非法: {factor}", None
    return "", candidate


def _feature_row_reason(
    item: Any,
    binding: Mapping[str, Any],
    raw_value: float,
    label: str,
) -> tuple[str, float | None]:
    """Validate one factor row against its binding; return (reason, scale)."""
    if not isinstance(item, Mapping):
        return f"{label} 因子贡献行格式非法", None
    reason, factor = _row_identity_reason(item, binding, label)
    if reason:
        return reason, None
    return _row_scale_reason(item, raw_value, factor, label)


def _shared_scale(scales: Sequence[float], label: str) -> tuple[str, float | None]:
    if not scales:
        return "", None
    reference = scales[0]
    for value in scales[1:]:
        if abs(value - reference) > 1e-9 * max(1.0, abs(reference)):
            return f"{label} 因子归一化口径不一致", None
    return "", reference


def _record_feature_reason(
    record: Mapping[str, Any],
    *,
    bindings: Sequence[Mapping[str, Any]],
    raw_contributions: Sequence[float],
    label: str,
) -> tuple[str, float | None]:
    """Require each factor row to match its bound model column, order and value.

    A row's original factor ID, declared source, panel column, model column and
    raw contribution must line up position-by-position with the actual model
    binding and the record's raw contribution vector.  Swapping two rows,
    relabelling a column or moving a value between factors is refused instead of
    silently reattributing the metric.  Returns the single normalization scale
    implied by the rows (``total = raw / scale``), or ``None`` if all raw values
    are zero.
    """
    features = record.get("features")
    if not isinstance(features, list):
        return f"{label} 因子贡献行缺失", None
    if len(features) != len(bindings):
        return f"{label} 因子贡献行数与模型绑定不一致", None
    scales: list[float] = []
    for position, (item, binding) in enumerate(zip(features, bindings, strict=True)):
        reason, candidate = _feature_row_reason(
            item, binding, float(raw_contributions[position]), label
        )
        if reason:
            return reason, None
        if candidate is not None:
            scales.append(candidate)
    return _shared_scale(scales, label)


def _record_numbers(
    record: Mapping[str, Any],
    *,
    expected_count: int,
    label: str,
) -> tuple[str, float | None, float | None, list[float]]:
    """Extract finite prediction/baseline/contribution numbers, or a reason."""
    raw_prediction = _finite_number(record.get("raw_prediction"))
    raw_baseline = _finite_number(record.get("raw_baseline"))
    if raw_prediction is None:
        return f"{label} 缺少有限的原始预测值", None, None, []
    if raw_baseline is None:
        return f"{label} 缺少有限的原始基线值", None, None, []
    raw_values = record.get("raw_contributions")
    if not isinstance(raw_values, (list, tuple)) or len(raw_values) != expected_count:
        return f"{label} 原始贡献向量缺失或长度与模型绑定不一致", None, None, []
    numbers = [_finite_number(value) for value in raw_values]
    if any(value is None for value in numbers):
        return f"{label} 原始贡献向量含缺失或非有限数值", None, None, []
    return (
        "",
        raw_prediction,
        raw_baseline,
        [float(value) for value in numbers if value is not None],
    )


def _normalized_score_reason(
    record: Mapping[str, Any],
    *,
    raw_prediction: float,
    raw_baseline: float,
    scale: float | None,
    label: str,
) -> str:
    """If a normalized score/baseline is present, it must use the row scale."""
    has_score = "score" in record
    has_baseline = "baseline" in record
    score = _finite_number(record.get("score")) if has_score else None
    baseline = _finite_number(record.get("baseline")) if has_baseline else None
    if has_score and score is None:
        return f"{label} score 不是有限数值"
    if has_baseline and baseline is None:
        return f"{label} baseline 不是有限数值"
    if scale is None or score is None or baseline is None:
        return ""
    expected = baseline + (raw_prediction - raw_baseline) / scale
    if abs(score - expected) > 1e-9 * max(1.0, abs(score)):
        return f"{label} 归一化分数与原始数值口径不一致"
    return ""


def _record_numeric_reason(
    record: Mapping[str, Any],
    *,
    bindings: Sequence[Mapping[str, Any]],
    removed_factors: set[str],
    label: str,
) -> str:
    """Require finite prediction/baseline/contributions and bound factor rows."""
    reason, raw_prediction, raw_baseline, numbers = _record_numbers(
        record, expected_count=len(bindings), label=label
    )
    if reason:
        return reason
    assert raw_prediction is not None and raw_baseline is not None
    gap = abs(raw_baseline + sum(numbers) - raw_prediction)
    if gap > 1e-9:
        return f"{label} 贡献与预测不可加（{gap:.3e}）"
    feature_reason, scale = _record_feature_reason(
        record,
        bindings=bindings,
        raw_contributions=numbers,
        label=label,
    )
    if feature_reason:
        return feature_reason
    score_reason = _normalized_score_reason(
        record,
        raw_prediction=raw_prediction,
        raw_baseline=raw_baseline,
        scale=scale,
        label=label,
    )
    if score_reason:
        return score_reason
    seen = {str(item.get("raw_feature") or "") for item in record.get("features") or []}
    removed_present = sorted(seen & removed_factors)
    if removed_present:
        return f"{label} 出现已删除因子的贡献: {', '.join(removed_present)}"
    return ""


def _record_attribution_reason(
    record: Mapping[str, Any],
    *,
    expected_factors: set[str],
    expected_intervals: Mapping[str, str],
    removed_factors: set[str],
    label: str,
) -> str:
    r"""Validate one captured slot record; return ``""`` when trustworthy."""
    if not str(record.get("slot") or "") or not str(record.get("asset") or ""):
        return f"{label} 槽位解释缺少明确槽位或资产"
    if str(record.get("explanation_kind")) != "treeshap":
        return f"{label} 不是实际 TreeSHAP"
    if str(record.get("model_origin")) != "run_model":
        return f"{label} 模型来源不是本次运行"
    model_reason = _record_model_reason(
        record,
        expected_factors=expected_factors,
        expected_intervals=expected_intervals,
        removed_factors=removed_factors,
        label=label,
    )
    if model_reason:
        return model_reason
    bindings = list((record.get("model") or {}).get("feature_bindings") or [])
    return _record_numeric_reason(
        record,
        bindings=bindings,
        removed_factors=removed_factors,
        label=label,
    )


def _binding_view(item: Mapping[str, Any]) -> dict[str, str]:
    return {
        "factor_id": str(item.get("factor_id") or ""),
        "source_interval": str(item.get("source_interval") or ""),
        "input_column": str(item.get("input_column") or ""),
        "model_column": str(item.get("model_column") or ""),
    }


def _payload_consistency_reason(
    payload: Mapping[str, Any], records: Sequence[Mapping[str, Any]], label: str
) -> str:
    """Ensure the run-level binding/digest summary matches every record."""
    digests = {str(value) for value in payload.get("model_digests") or []}
    declared = [_binding_view(item) for item in payload.get("feature_bindings") or []]
    for record in records:
        model = record.get("model") or {}
        record_bindings = [_binding_view(item) for item in model.get("feature_bindings") or []]
        if declared and record_bindings != declared:
            return f"{label} 汇总特征绑定与记录不一致"
        if digests and str(model.get("model_digest") or "") not in digests:
            return f"{label} 记录模型摘要未包含在汇总摘要中"
    return ""


def _slot_attribution_reason(
    payload: Mapping[str, Any] | None,
    *,
    expected_factors: set[str],
    expected_intervals: Mapping[str, str],
    removed_factors: set[str],
    label: str,
) -> str:
    r"""Return a stable reason when a captured run cannot be trusted, else ``""``.

    A run is trustworthy only when every record is real TreeSHAP from a model of
    this run, carries every declared factor with its declared source interval,
    has no extra or removed factor, and its contributions add back to its
    prediction.
    """
    if payload is None:
        return f"{label} 未捕获槽位解释"
    records = payload.get("records") or []
    if str(payload.get("status")) == "unavailable" or not records:
        reason = str(payload.get("reason") or "无可用槽位解释")
        return reason if reason.startswith(f"{label} ") else f"{label} {reason}"
    for record in records:
        reason = _record_attribution_reason(
            record,
            expected_factors=expected_factors,
            expected_intervals=expected_intervals,
            removed_factors=removed_factors,
            label=label,
        )
        if reason:
            return reason
    return _payload_consistency_reason(payload, records, label)


def _factor_diff(actual: Mapping[str, Any] | set[str], expected: set[str]) -> str:
    """Human-readable missing/extra factor names for an unavailable reason."""
    present = set(actual)
    missing = sorted(expected - present)
    extra = sorted(present - expected)
    parts = []
    if missing:
        parts.append("缺 " + ", ".join(missing))
    if extra:
        parts.append("多 " + ", ".join(extra))
    return "; ".join(parts) or "未知"


def sanitize_slot_capture(
    payload: Mapping[str, Any] | None,
    *,
    expected_factors: Sequence[str],
    expected_intervals: Mapping[str, str],
    removed_factors: Sequence[str],
    label: str,
) -> dict[str, Any] | None:
    """Return one run's capture, stripped of contributions when untrustworthy.

    An invalid record invalidates the *whole side*: the returned block keeps the
    coverage facts and a stable reason, but no records, bindings or numbers.  A
    caller must store this sanitized block in the run report, so a failed side
    cannot keep leaking contributions through ``baseline``/``variant`` blocks
    while only the top-level aggregate is empty.
    """
    if payload is None:
        return None
    reason = _slot_attribution_reason(
        payload,
        expected_factors=set(expected_factors),
        expected_intervals=expected_intervals,
        removed_factors=set(removed_factors),
        label=label,
    )
    if not reason:
        return dict(payload)
    return {
        **payload,
        "status": "unavailable",
        "reason": reason,
        "records": [],
        "feature_bindings": [],
        "model_digests": [],
        # Slot/asset identity is a fact, not a contribution: keep it so the
        # failed side still shows what was attempted, just without numbers.
        "decisions": _slot_summary(payload),
    }


def _slot_block(
    *,
    baseline_ref: str,
    variant_ref: str,
    kind_label: str,
    baseline_slots: Mapping[str, Any] | None,
    variant_slots: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Shared identity/coverage part of a slot-attribution report block."""
    return {
        "kind": kind_label,
        "model_origin": "run_model",
        # ``features[*].mean_abs_shap``/``share`` come from the validated raw
        # contribution vector, not a per-record arbitrary normalized total.
        "aggregation": "mean_abs_raw_shap",
        "model_ref": {"baseline": baseline_ref, "variant": variant_ref},
        "coverage": {
            "baseline": dict((baseline_slots or {}).get("coverage") or {}),
            "variant": dict((variant_slots or {}).get("coverage") or {}),
        },
        "decisions": {
            "baseline": _slot_summary(baseline_slots or {}),
            "variant": _slot_summary(variant_slots or {}),
        },
    }


def _side_features(payload: Mapping[str, Any] | None, reason: str) -> list[dict[str, Any]]:
    """Return aggregated numbers only for a trusted side, else an empty list."""
    if reason:
        return []
    return _aggregate_slot_features((payload or {}).get("records") or [])


def _side_model(payload: Mapping[str, Any] | None, reason: str) -> dict[str, Any]:
    if reason:
        return {"digests": [], "feature_bindings": []}
    source = payload or {}
    return {
        "digests": list(source.get("model_digests") or []),
        "feature_bindings": list(source.get("feature_bindings") or []),
    }


def _slot_side_states(
    *,
    baseline_slots: Mapping[str, Any] | None,
    variant_slots: Mapping[str, Any] | None,
    kept_features: Sequence[str],
    removed_features: Sequence[str],
    kept_intervals: Mapping[str, str] | None,
    removed_intervals: Mapping[str, str] | None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Validate both sides and return ``(reasons, model, features)`` per side."""
    reasons = {
        "baseline": _slot_attribution_reason(
            baseline_slots,
            expected_factors=set(kept_features) | set(removed_features),
            expected_intervals={**(kept_intervals or {}), **(removed_intervals or {})},
            removed_factors=set(),
            label="baseline",
        ),
        "variant": _slot_attribution_reason(
            variant_slots,
            expected_factors=set(kept_features),
            expected_intervals=dict(kept_intervals or {}),
            removed_factors=set(removed_features),
            label="variant",
        ),
    }
    model = {
        "baseline": _side_model(baseline_slots, reasons["baseline"]),
        "variant": _side_model(variant_slots, reasons["variant"]),
    }
    features = {
        "baseline": _side_features(baseline_slots, reasons["baseline"]),
        "variant": _side_features(variant_slots, reasons["variant"]),
    }
    return reasons, model, features


def _sides_block(reasons: Mapping[str, str]) -> dict[str, dict[str, str]]:
    return {
        label: {
            "status": "unavailable" if reason else "available",
            "reason": reason,
        }
        for label, reason in reasons.items()
    }


def _slot_attribution_payload(
    *,
    baseline_ref: str,
    variant_ref: str,
    kind_label: str,
    baseline_slots: Mapping[str, Any] | None,
    variant_slots: Mapping[str, Any] | None,
    kept_features: Sequence[str],
    removed_features: Sequence[str],
    kept_intervals: Mapping[str, str] | None,
    removed_intervals: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Report block built from two real runs' captured slot explanations.

    Each side is validated independently: a bad record blanks only that side's
    contributions while its coverage and reason stay visible, and the healthy
    side keeps its own verified facts.  The top-level status is ``unavailable``
    whenever either side is untrusted.
    """
    block = _slot_block(
        baseline_ref=baseline_ref,
        variant_ref=variant_ref,
        kind_label=kind_label,
        baseline_slots=baseline_slots,
        variant_slots=variant_slots,
    )
    reasons, model, features = _slot_side_states(
        baseline_slots=baseline_slots,
        variant_slots=variant_slots,
        kept_features=kept_features,
        removed_features=removed_features,
        kept_intervals=kept_intervals,
        removed_intervals=removed_intervals,
    )
    failed = [reason for reason in reasons.values() if reason]
    if failed:
        return {
            **block,
            "status": "unavailable",
            "reason": "；".join(failed),
            "sides": _sides_block(reasons),
            "model": model,
            "features": features,
        }
    if any(item["feature"] in set(removed_features) for item in features["variant"]):
        reasons["variant"] = "variant 出现已删除因子的贡献"
        return {
            **block,
            "status": "unavailable",
            "reason": reasons["variant"],
            "sides": _sides_block(reasons),
            "model": {**model, "variant": {"digests": [], "feature_bindings": []}},
            "features": {"baseline": features["baseline"], "variant": []},
        }
    truncated = bool(
        block["coverage"]["baseline"].get("truncated")
        or block["coverage"]["variant"].get("truncated")
    )
    return {
        **block,
        "status": "partial" if truncated else "available",
        "reason": "部分槽位因捕获上限未纳入" if truncated else "",
        "sides": _sides_block(reasons),
        "model": model,
        "features": features,
    }


def _attribution_kind_labels(strategy_cls: Any) -> tuple[str | None, str, str]:
    """Return ``(kind, slot_kind, label)`` for a strategy's attribution contract."""
    from quantide.service.attribution import attribution_kind

    kind = attribution_kind(strategy_cls)
    slot_kind = str(getattr(strategy_cls, "DECISION_ATTRIBUTION", "") or "")
    return kind, slot_kind, kind or slot_kind or ""


def _legacy_attribution_payload(
    strategy_cls: Any,
    *,
    baseline_ref: str,
    variant_ref: str,
    baseline_features: Sequence[Mapping[str, Any]],
    variant_features: Sequence[Mapping[str, Any]],
    collected: bool,
) -> dict[str, Any]:
    """Describe the pre-slot behaviour: date-based or undecided strategies."""
    kind, slot_kind, kind_label = _attribution_kind_labels(strategy_cls)
    if kind is not None:
        if not collected:
            status, reason = "unavailable", "本切片不计算 SHAP"
        elif not baseline_features and not variant_features:
            status, reason = "unavailable", "没有可用的预测归因"
        else:
            status, reason = "available", ""
    elif slot_kind:
        status = "decision_slot_only"
        reason = (
            "该策略只在逐决策槽位（模型实例 + 冻结输入）上提供 "
            f"{slot_kind}；报告按成交日取数，本切片尚未传入槽位，未生成 SHAP 数字"
        )
    else:
        status, reason = "unsupported_strategy", "策略未声明逐次预测归因，未生成 SHAP"
    return {
        "status": status,
        "reason": reason,
        "kind": kind_label,
        "model_ref": {"baseline": baseline_ref, "variant": variant_ref},
        "features": {
            "baseline": [] if not collected else list(baseline_features),
            "variant": [] if not collected else list(variant_features),
        },
    }


def attribution_payload(
    strategy_cls: Any,
    *,
    baseline_ref: str,
    variant_ref: str,
    baseline_features: Sequence[Mapping[str, Any]] = (),
    variant_features: Sequence[Mapping[str, Any]] = (),
    collected: bool = False,
    baseline_slots: Mapping[str, Any] | None = None,
    variant_slots: Mapping[str, Any] | None = None,
    kept_features: Sequence[str] = (),
    removed_features: Sequence[str] = (),
    kept_intervals: Mapping[str, str] | None = None,
    removed_intervals: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Describe attribution from actual-run slot captures, never by guessing.

    When ``baseline_slots``/``variant_slots`` are supplied, every record must be
    a real ``treeshap`` payload from this run with a verifiable model digest,
    additive contributions and a factor set matching the run's contract.  A
    removed factor appearing in the variant (or any mismatch) makes the whole
    block ``unavailable`` with no numbers.  The legacy date-based/undecided
    behaviour is unchanged when no slot captures are passed.
    """
    if baseline_slots is not None or variant_slots is not None:
        return _slot_attribution_payload(
            baseline_ref=baseline_ref,
            variant_ref=variant_ref,
            kind_label=_attribution_kind_labels(strategy_cls)[2],
            baseline_slots=baseline_slots,
            variant_slots=variant_slots,
            kept_features=kept_features,
            removed_features=removed_features,
            kept_intervals=kept_intervals,
            removed_intervals=removed_intervals,
        )
    return _legacy_attribution_payload(
        strategy_cls,
        baseline_ref=baseline_ref,
        variant_ref=variant_ref,
        baseline_features=baseline_features,
        variant_features=variant_features,
        collected=collected,
    )


def snapshot_payload(snapshot: Any) -> dict[str, Any]:
    """Reduce a signed snapshot to reproducible identity facts."""
    return {
        "digest": snapshot.digest,
        "schema": snapshot.schema,
        "source": snapshot.source,
        "interval": snapshot.interval,
        "assets": list(snapshot.assets),
        "sessions": snapshot.sessions,
        "history_start": snapshot.history_start.isoformat(),
        "window_start": snapshot.window_start.isoformat(),
        "end": snapshot.end.isoformat(),
        "rows": snapshot.rows,
        "minute_rows": snapshot.minute_rows,
        "warmup_sessions": snapshot.warmup_sessions,
        "tables": [
            {"name": table.name, "rows": table.rows, "digest": table.digest}
            for table in snapshot.tables
        ],
    }


def materialize_signed_market(
    strategy_cls: Any,
    config: Mapping[str, Any],
    *,
    start: dt.date,
    end: dt.date,
    data_home: str = "",
    expected_digest: str = "",
) -> tuple[Any, Path]:
    """Sign the local market once and write the exact bytes both runs replay."""
    from quantide.service.local_market_snapshot import (
        LocalMarketIncomplete,
        read_materialized_market,
        write_local_market,
    )
    from quantide.service.strategy_gate import read_market_for
    from quantide.service.strategy_market import TunnelEnvironmentError

    try:
        frames = read_market_for(
            strategy_cls, dict(config), start=start, end=end, data_home=data_home or None
        )
    except (LocalMarketIncomplete, TunnelEnvironmentError) as exc:
        raise AblationContractError("snapshot_unavailable", str(exc)) from exc
    directory = Path(tempfile.mkdtemp(prefix="quantide-ablation-snapshot-"))
    try:
        write_local_market(frames, directory)
        verified = read_materialized_market(directory).snapshot
    except (LocalMarketIncomplete, TunnelEnvironmentError, OSError) as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise AblationContractError("snapshot_mismatch", str(exc)) from exc
    if verified.digest != frames.snapshot.digest:
        shutil.rmtree(directory, ignore_errors=True)
        raise AblationContractError(
            "snapshot_mismatch",
            f"物化行情签名 {verified.digest} 与签名快照 {frames.snapshot.digest} 不一致",
        )
    if expected_digest and verified.digest != expected_digest:
        shutil.rmtree(directory, ignore_errors=True)
        raise AblationContractError(
            "snapshot_mismatch",
            f"行情签名 {verified.digest} 与调用方固定快照 {expected_digest} 不一致",
        )
    return verified, directory


def verify_materialized_market(directory: Path, expected_digest: str) -> None:
    """Refuse a run when the shared snapshot bytes moved after signing."""
    from quantide.service.local_market_snapshot import (
        LocalMarketIncomplete,
        read_materialized_market,
    )

    try:
        actual = read_materialized_market(directory).snapshot.digest
    except (LocalMarketIncomplete, OSError) as exc:
        raise AblationContractError("snapshot_mismatch", str(exc)) from exc
    if actual != expected_digest:
        raise AblationContractError(
            "snapshot_mismatch",
            f"两次回测之间的行情内容变化：{actual} != {expected_digest}",
        )
