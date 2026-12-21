"""Pre-connection coverage gate for new data providers.

Before a provider may be connected/switched in, the framework inspects its
declared capabilities and a bounded preview read:

* required datasets: ``calendar``, ``security_list``, ``bars:1d``,
  ``adj_factor``, ``limit_price``;
* required daily values: date/asset + OHLCVA only (a column that is absent or
  entirely NULL is missing);
* ST is optional and accepted only through the standalone ``st_status``
  dataset.  Missing/unavailable ``st_status`` warns but never blocks;
* ``bars:30m`` is optional -> unavailable means a daily-only connection;
* an optional dataset declared available (not in ``unavailable_reasons``) is
  preview-checked like a required one: an error, empty read or contract
  violation blocks with a hint to declare it unavailable instead.

The same assessment runs inside the isolated preview child (which imports the
provider), so all callers consume plain JSON without loading provider code.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import polars as pl

from quantide.data.datasets.ports import DatasetCapability
from quantide.data.datasets.schema import (
    OPTIONAL_DATASETS,
    REQUIRED_DATASETS,
    DatasetId,
    normalize_market,
    schema_for,
)
from quantide.data.datasets.validation import validate_frame

REQUIRED_DAILY_FIELDS: tuple[str, ...] = tuple(schema_for("bars:1d").columns)
ST_WARNING_MISSING = (
    "未声明独立 st_status（PIT 历史 ST）：不会存储 ST；is_st 缺失或为空按非 ST 处理，"
    "回测无法排除 ST，策略与实际投资行为可能不一致。"
)
DAILY_ONLY_WARNING = "未提供 30 分钟线（bars:30m）：仅接入日线数据，30 分钟策略不可用。"

_DATASET_INTERVALS: dict[str, str] = {"bars:1d": "1d", "bars:30m": "30m"}


@dataclass
class _Evidence:
    missing_datasets: list[str] = field(default_factory=list)
    missing_markets: list[str] = field(default_factory=list)
    blocking_reasons: list[str] = field(default_factory=list)
    invalid: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)


def _capability_markets(capabilities: Sequence[DatasetCapability], dataset: str) -> set[str]:
    expected = _DATASET_INTERVALS.get(dataset)
    markets: set[str] = set()
    for capability in capabilities:
        if capability.dataset != dataset:
            continue
        if expected is not None and capability.interval != expected:
            continue
        for market in capability.markets:
            try:
                markets.add(normalize_market(market))
            except ValueError:
                continue
    return markets


def _declared_datasets(capabilities: Sequence[DatasetCapability]) -> list[str]:
    declared: set[str] = set()
    for capability in capabilities:
        expected = _DATASET_INTERVALS.get(capability.dataset)
        if expected is not None and capability.interval != expected:
            continue
        declared.add(capability.dataset)
    return sorted(declared)


def _daily_field_gaps(frame: pl.DataFrame) -> list[str]:
    """Return blocking missing fields; ST is judged by the st_status declaration."""
    if frame is None or frame.is_empty():
        return list(REQUIRED_DAILY_FIELDS)
    return [
        name
        for name in REQUIRED_DAILY_FIELDS
        if name not in frame.columns or frame[name].null_count() == frame.height
    ]


def _assess_declaration(
    dataset: str,
    capabilities: Sequence[DatasetCapability],
    target_markets: set[str],
    evidence: _Evidence,
) -> bool:
    declared = _capability_markets(capabilities, dataset)
    if not declared:
        if dataset not in evidence.missing_datasets:
            evidence.missing_datasets.append(dataset)
            evidence.blocking_reasons.append(f"缺少必需数据集 {dataset}")
        return False
    if target_markets:
        uncovered = sorted(target_markets - declared)
        if uncovered:
            evidence.missing_markets.extend(f"{dataset}:{market}" for market in uncovered)
            evidence.blocking_reasons.append(f"{dataset} 未覆盖 {'、'.join(uncovered)}")
    return True


def _assess_contract(
    dataset: DatasetId,
    frame: pl.DataFrame,
    evidence: _Evidence,
    *,
    hint: str = "",
) -> None:
    violations = validate_frame(dataset, frame)
    if violations:
        first = violations[0]
        evidence.invalid.append(
            {"dataset": dataset, "field": first.field, "message": first.message}
        )
        evidence.blocking_reasons.append(
            f"{dataset} 不符合标准契约：{first.field} {first.message}{hint}"
        )
        return
    if dataset != "bars:1d":
        return
    fields = _daily_field_gaps(frame)
    evidence.missing_fields.extend(fields)
    if fields:
        evidence.blocking_reasons.append("bars:1d 缺少必需字段数据：" + "、".join(fields))


def _assess_preview_dataset(
    dataset: DatasetId,
    preview_frames: Mapping[str, pl.DataFrame],
    errors: Mapping[str, str],
    evidence: _Evidence,
    *,
    hint: str = "",
) -> None:
    frame = preview_frames.get(dataset)
    if frame is None or frame.is_empty():
        reason = errors.get(dataset) or f"{dataset} 预览读取为空"
        if dataset not in evidence.missing_datasets:
            evidence.missing_datasets.append(dataset)
        evidence.blocking_reasons.append(f"{dataset} 没有可用数据：{reason}{hint}")
        return
    _assess_contract(dataset, frame, evidence, hint=hint)


def _assess_core_datasets(
    capabilities: Sequence[DatasetCapability],
    preview_frames: Mapping[str, pl.DataFrame],
    errors: Mapping[str, str],
) -> tuple[set[str], _Evidence]:
    target_markets = _capability_markets(capabilities, "bars:1d")
    evidence = _Evidence()
    if not target_markets:
        evidence.missing_datasets.append("bars:1d")
        evidence.blocking_reasons.append('未声明 bars:1d（日线）覆盖或缺少 interval="1d"')
    if not capabilities:
        evidence.blocking_reasons.append("Provider 未声明任何数据集能力")
    for dataset in REQUIRED_DATASETS:
        if not _assess_declaration(dataset, capabilities, target_markets, evidence):
            continue
        _assess_preview_dataset(dataset, preview_frames, errors, evidence)
    return target_markets, evidence


def _has_optional_capability(capabilities: Sequence[DatasetCapability], dataset: str) -> bool:
    if dataset == "bars:30m":
        return any(
            capability.dataset == dataset and capability.interval == "30m"
            for capability in capabilities
        )
    return any(capability.dataset == dataset for capability in capabilities)


def _optional_text(code: str, unavailable_reasons: Mapping[str, str]) -> str:
    if code == "daily_only":
        reason = str(unavailable_reasons.get("bars:30m") or "").strip()
        return f"{DAILY_ONLY_WARNING}（原因：{reason}）" if reason else DAILY_ONLY_WARNING
    reason = str(unavailable_reasons.get("st_status") or "").strip()
    return f"{ST_WARNING_MISSING}（原因：{reason}）" if reason else ST_WARNING_MISSING


def _optional_unavailable(
    capabilities: Sequence[DatasetCapability],
    dataset: str,
    unavailable_reasons: Mapping[str, str],
) -> bool:
    """Return whether an optional dataset is declared unavailable or undeclared."""
    return dataset in unavailable_reasons or not _has_optional_capability(capabilities, dataset)


def _optional_warnings(
    capabilities: Sequence[DatasetCapability],
    evidence: _Evidence,
    unavailable_reasons: Mapping[str, str],
) -> bool:
    daily_only = _optional_unavailable(capabilities, "bars:30m", unavailable_reasons)
    if daily_only:
        evidence.warnings.append("daily_only")
    if _optional_unavailable(capabilities, "st_status", unavailable_reasons):
        evidence.warnings.append("st_missing")
    evidence.warnings = list(dict.fromkeys(evidence.warnings))
    return daily_only


_OPTIONAL_UNUSABLE_HINT = "；若数据源不提供该数据集，请勿声明能力，应将其写入 unavailable_reasons"


def _assess_optional_datasets(
    capabilities: Sequence[DatasetCapability],
    preview_frames: Mapping[str, pl.DataFrame],
    errors: Mapping[str, str],
    evidence: _Evidence,
    unavailable_reasons: Mapping[str, str],
) -> list[str]:
    """Block only optional datasets that claimed to be available but failed preview."""
    optional_missing: list[str] = []
    for dataset in OPTIONAL_DATASETS:
        if _optional_unavailable(capabilities, dataset, unavailable_reasons):
            optional_missing.append(dataset)
            continue
        _assess_preview_dataset(
            dataset, preview_frames, errors, evidence, hint=_OPTIONAL_UNUSABLE_HINT
        )
    return optional_missing


def _approved(evidence: _Evidence) -> bool:
    return not (
        evidence.missing_datasets
        or evidence.missing_markets
        or evidence.missing_fields
        or evidence.invalid
    )


def assess_provider_coverage(
    provider_id: str,
    capabilities: Sequence[DatasetCapability],
    preview_frames: Mapping[str, pl.DataFrame],
    *,
    preview_errors: Mapping[str, str] | None = None,
    unavailable_reasons: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Assess the minimum dataset/field coverage of one provider.

    ``preview_frames`` holds bounded reads for declared required datasets; a
    missing or empty frame counts as missing coverage.  The result is plain JSON
    for a child process boundary and for the Web UI.
    """
    errors = dict(preview_errors or {})
    reasons = {str(key): str(value) for key, value in (unavailable_reasons or {}).items()}
    target_markets, evidence = _assess_core_datasets(capabilities, preview_frames, errors)
    daily_only = _optional_warnings(capabilities, evidence, reasons)
    optional_missing = _assess_optional_datasets(
        capabilities, preview_frames, errors, evidence, reasons
    )
    if not _approved(evidence) and not evidence.blocking_reasons:
        evidence.blocking_reasons.append("必需数据覆盖不完整，不能接入")
    return {
        "provider_id": provider_id,
        "approved": _approved(evidence),
        "required": list(REQUIRED_DATASETS),
        "declared": _declared_datasets(capabilities),
        "markets": sorted(target_markets),
        "missing_datasets": list(dict.fromkeys(evidence.missing_datasets)),
        "missing_markets": list(dict.fromkeys(evidence.missing_markets)),
        "missing_fields": list(dict.fromkeys(evidence.missing_fields)),
        "invalid": evidence.invalid,
        "warnings": evidence.warnings,
        "warning_texts": [_optional_text(code, reasons) for code in evidence.warnings],
        "unavailable_reasons": reasons,
        "blocking_reasons": list(dict.fromkeys(evidence.blocking_reasons)),
        "daily_only": daily_only,
        "optional_missing": optional_missing,
        "preview_rows": {
            dataset: int(frame.height)
            for dataset, frame in preview_frames.items()
            if isinstance(frame, pl.DataFrame)
        },
    }


def blocking_text(report: Mapping[str, Any]) -> str:
    reasons = report.get("blocking_reasons") or []
    if not reasons and report.get("approved") is False:
        return "必需数据覆盖不完整，不能接入"
    return "；".join(str(reason) for reason in reasons)


__all__ = [
    "DAILY_ONLY_WARNING",
    "REQUIRED_DAILY_FIELDS",
    "ST_WARNING_MISSING",
    "assess_provider_coverage",
    "blocking_text",
]
