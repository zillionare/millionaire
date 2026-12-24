"""Data wind tunnel: L1 contract, L2 sample comparison, L3 invariants.

The verdict follows the story: PASS / FAIL / INCONCLUSIVE / STALE / UNVERIFIED.
Budget or timeout exhaustion is INCONCLUSIVE; a genuine contract or sample
mismatch is FAIL.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Literal, Protocol, cast

import polars as pl

from quantide.data.datasets.compare import Difference, compare_frames, missing_keys
from quantide.data.datasets.errors import ErrorCode, ProviderError, classify
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, capability_payload
from quantide.data.datasets.samples import SampleManifest
from quantide.data.datasets.schema import (
    CORE_DATASETS,
    OPTIONAL_DATASETS,
    DatasetId,
    schema_for,
)
from quantide.data.datasets.scope import sample_scope_for
from quantide.data.datasets.static_scan import SCAN_VERSION
from quantide.data.datasets.validation import Violation, validate_frame

#: Include ``SCAN_VERSION`` so tightening static-scan rules invalidates old PASS verdicts.
CHECKER_VERSION = f"1.1.0+scan-{SCAN_VERSION}"

#: Per-dataset minimum rows and distinct trading days for a PASS-eligible L2.
L2_MINIMUMS: dict[DatasetId, tuple[int, int]] = {
    "calendar": (30, 3),
    "security_list": (9, 0),
    "bars:1d": (200, 3),
    "bars:30m": (200, 3),
    "st_status": (60, 3),
    "limit_price": (60, 3),
    "adj_factor": (60, 3),
    "security_history": (5, 0),
}

#: Required recent-layer cases, plus the markets that make each one relevant.
REQUIRED_CASES: dict[DatasetId, tuple[tuple[str, frozenset[str]], ...]] = {
    "calendar": (("holiday_edge", frozenset()),),
    "security_list": (
        ("listed", frozenset()),
        ("delisted", frozenset()),
        ("delisting_period", frozenset()),
    ),
    "bars:1d": (
        ("ex_dividend", frozenset()),
        ("ipo_first_day", frozenset()),
        ("limit_20pct", frozenset({"SH", "SZ"})),
        ("limit_30pct", frozenset({"BJ"})),
    ),
    "bars:30m": (("lunch_edge", frozenset()),),
    "st_status": (("st_on", frozenset()), ("st_off", frozenset())),
    "limit_price": (
        ("limit_20pct", frozenset({"SH", "SZ"})),
        ("limit_30pct", frozenset({"BJ"})),
    ),
    "adj_factor": (("ex_dividend", frozenset()),),
    # interfaces §3.4: `suspended_listing` is a legal status value but no real
    # source publishes it (D-17), so it is deliberately not a required case.
    "security_history": (
        ("rename", frozenset()),
        ("code_change", frozenset()),
    ),
}


class Status(StrEnum):
    """Five-state verdict plus the two check-only outcomes."""

    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    STALE = "STALE"
    UNVERIFIED = "UNVERIFIED"
    WARN = "WARN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


STATUS_PASS = Status.PASS
STATUS_FAIL = Status.FAIL
STATUS_INCONCLUSIVE = Status.INCONCLUSIVE
STATUS_STALE = Status.STALE
STATUS_UNVERIFIED = Status.UNVERIFIED
STATUS_WARN = Status.WARN
STATUS_NOT_APPLICABLE = Status.NOT_APPLICABLE

Verdict = Status
CheckStatus = Status


class ReadCallable(Protocol):
    """Callable that returns one dataset frame for a request."""

    def __call__(self, request: DatasetRequest) -> pl.DataFrame: ...


@dataclass(frozen=True)
class CoverageReport:
    """What the tunnel actually compared."""

    compared_start: str | None = None
    compared_end: str | None = None
    rows_compared: int = 0
    days_compared: int = 0
    cases_seen: tuple[str, ...] = ()
    cases_missing: tuple[str, ...] = ()
    declared_range: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "compared_start": self.compared_start,
            "compared_end": self.compared_end,
            "rows_compared": self.rows_compared,
            "days_compared": self.days_compared,
            "cases_seen": list(self.cases_seen),
            "cases_missing": list(self.cases_missing),
            "declared_range": {key: list(value) for key, value in self.declared_range.items()},
        }


@dataclass(frozen=True)
class WindTunnelCheck:
    """One layer's outcome for one dataset."""

    check_id: str
    layer: Literal["L1", "L2", "L3"]
    dataset: DatasetId
    required: bool
    status: CheckStatus
    message: str = ""
    sample_size: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "layer": self.layer,
            "dataset": self.dataset,
            "required": self.required,
            "status": self.status,
            "message": self.message,
            "sample_size": self.sample_size,
            "details": self.details,
        }


@dataclass(frozen=True)
class ProviderWindTunnelReport:
    """The versioned, fingerprinted verdict for one provider."""

    run_id: str
    provider_id: str
    status: Verdict
    fingerprint: str
    sample_version: str
    checker_version: str
    coverage: CoverageReport
    checks: tuple[WindTunnelCheck, ...]
    first_difference: Difference | None
    generated_at: str
    st_verified: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "provider_id": self.provider_id,
            "status": self.status,
            "fingerprint": self.fingerprint,
            "sample_version": self.sample_version,
            "checker_version": self.checker_version,
            "coverage": self.coverage.as_dict(),
            "checks": [check.as_dict() for check in self.checks],
            "first_difference": (
                self.first_difference.as_dict() if self.first_difference is not None else None
            ),
            "generated_at": self.generated_at,
            "st_verified": self.st_verified,
        }


def provider_fingerprint(
    *,
    source_hash: str,
    capabilities: tuple[DatasetCapability, ...],
    sample_version: str,
    sample_digest: str = "",
    checker_version: str = CHECKER_VERSION,
) -> str:
    """Fingerprint the provider source, declarations, sample and checker versions."""
    payload = {
        "source_hash": source_hash,
        "capabilities": [
            capability_payload(capability)
            for capability in sorted(
                capabilities, key=lambda item: (item.dataset, item.interval or "")
            )
        ],
        "sample_version": sample_version,
        "sample_digest": sample_digest,
        "checker_version": checker_version,
    }
    import json

    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _sample_dates(sample: pl.DataFrame) -> list[dt.date]:
    if "date" not in sample.columns or sample.is_empty():
        return []
    column = sample["date"]
    if column.dtype == pl.Date:
        values = column.drop_nulls().unique().to_list()
    else:
        values = [value.date() for value in column.drop_nulls().unique().to_list()]
    return sorted(value for value in values if isinstance(value, dt.date))


def _declared_dates(capability: DatasetCapability) -> tuple[dt.date | None, dt.date | None]:
    start = dt.date.fromisoformat(capability.start) if capability.start else None
    end = dt.date.fromisoformat(capability.end) if capability.end else None
    return start, end


def _required_cases(dataset: DatasetId, capability: DatasetCapability) -> tuple[str, ...]:
    markets = capability.normalized_markets()
    required: list[str] = []
    for case, applies_to in REQUIRED_CASES.get(dataset, ()):
        if applies_to and not (applies_to & markets):
            continue
        required.append(case)
    return tuple(required)


def _coverage(
    dataset: DatasetId,
    capability: DatasetCapability,
    expected: pl.DataFrame,
    got: pl.DataFrame,
) -> tuple[CoverageReport, list[str]]:
    cases_in_sample = (
        set(expected["case"].drop_nulls().to_list()) if "case" in expected.columns else set()
    )
    required = _required_cases(dataset, capability)
    missing = [case for case in required if case not in cases_in_sample]
    start, end = _declared_dates(capability)
    dates = _sample_dates(expected)
    report = CoverageReport(
        compared_start=dates[0].isoformat() if dates else None,
        compared_end=dates[-1].isoformat() if dates else None,
        rows_compared=got.height,
        days_compared=len(dates),
        cases_seen=tuple(sorted(cases_in_sample & set(required))),
        cases_missing=tuple(missing),
        declared_range={
            dataset: (
                start.isoformat() if start else None,
                end.isoformat() if end else None,
            )
        },
    )
    return report, missing


#: Only volume/amount may qualify as a minor cross-source rounding difference.
_MINOR_FIELDS = frozenset({"volume", "amount"})
_MINOR_MAX_RELATIVE = 1e-3
_MINOR_MAX_RATIO = 0.02
_SUMMARY_SAMPLE_LIMIT = 5


def _finite_positive(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _difference_metrics(
    difference: Difference,
) -> tuple[float | None, float | None, bool]:
    """Return (abs_diff, rel_diff, is_minor_candidate) for one mismatch."""
    expected = _finite_positive(difference.expected)
    got = _finite_positive(difference.got)
    if expected is None or got is None:
        return None, None, False
    abs_diff = abs(got - expected)
    rel_diff = abs_diff / max(abs(expected), abs(got), 1e-12)
    minor = difference.field in _MINOR_FIELDS and rel_diff <= _MINOR_MAX_RELATIVE
    return abs_diff, rel_diff, minor


def _empty_bucket() -> dict[str, Any]:
    return {"count": 0, "max_abs_diff": None, "max_rel_diff": None}


def _merge_bucket(bucket: dict[str, Any], abs_diff: float | None, rel_diff: float | None) -> None:
    bucket["count"] += 1
    for key, value in (("max_abs_diff", abs_diff), ("max_rel_diff", rel_diff)):
        if value is not None and (bucket[key] is None or value > bucket[key]):
            bucket[key] = value


def _sample_row(item: Difference) -> dict[str, Any]:
    return {
        "date": item.date,
        "asset": item.asset,
        "field": item.field,
        "expected": item.expected,
        "got": item.got,
    }


def summarize_differences(differences: list[Difference], rows_compared: int) -> dict[str, Any]:
    """Summarise L2 mismatches and whether they are only minor volume/amount rounding.

    ``minor_only`` is intentionally strict: positive count/rows, only volume or
    amount, every pair finite and positive, max relative error within 0.1%, and at
    most 2% of compared rows.  The L2 verdict itself still stays ``FAIL``.
    """
    diff_count = len(differences)
    ratio = (diff_count / rows_compared) if rows_compared > 0 else 0.0
    fields: dict[str, dict[str, Any]] = {}
    samples: list[dict[str, Any]] = []
    all_minor = diff_count > 0 and rows_compared > 0
    max_relative = 0.0
    for item in differences:
        abs_diff, rel_diff, candidate = _difference_metrics(item)
        all_minor = all_minor and candidate
        max_relative = max(max_relative, rel_diff or 0.0)
        bucket = fields.setdefault(item.field, _empty_bucket())
        _merge_bucket(bucket, abs_diff, rel_diff)
        if len(samples) < _SUMMARY_SAMPLE_LIMIT:
            samples.append(_sample_row(item))
    minor_only = all_minor and max_relative <= _MINOR_MAX_RELATIVE and ratio <= _MINOR_MAX_RATIO
    return {
        "rows_compared": rows_compared,
        "diff_count": diff_count,
        "diff_ratio": ratio,
        "fields": fields,
        "samples": samples,
        "minor_only": minor_only,
    }


def _l1_check(dataset: DatasetId, frame: pl.DataFrame) -> WindTunnelCheck:
    violations: list[Violation] = validate_frame(dataset, frame)
    if violations:
        first = violations[0]
        return WindTunnelCheck(
            check_id="L1.contract",
            layer="L1",
            dataset=dataset,
            required=True,
            status=STATUS_FAIL,
            message=f"{first.field}: {first.message}",
            sample_size=frame.height,
            details={"violations": [violation.message for violation in violations[:10]]},
        )
    return WindTunnelCheck(
        check_id="L1.contract",
        layer="L1",
        dataset=dataset,
        required=True,
        status=STATUS_PASS,
        sample_size=frame.height,
    )


def _continuity_check(
    dataset: DatasetId, expected: pl.DataFrame, got: pl.DataFrame
) -> tuple[WindTunnelCheck, Difference] | None:
    first, continuity = adj_factor_continuity(expected, got)
    if first is None:
        return None
    check = WindTunnelCheck(
        check_id="L2.sample",
        layer="L2",
        dataset=dataset,
        required=True,
        status=STATUS_FAIL,
        message=(
            f"{first.asset} {first.date} adj_factor "
            f"乘性连续性校验失败：{ADJ_FACTOR_CONTINUITY_HINT}"
        ),
        sample_size=got.height,
        details={"differences": 1, "hint": ADJ_FACTOR_CONTINUITY_HINT, "continuity": continuity},
    )
    return check, first


def _effective_missing_expected(dataset: DatasetId, expected: pl.DataFrame) -> pl.DataFrame:
    """Allow omissions only for no-trade rows certified by the reference data."""
    if dataset == "limit_price" and {"status", "up_limit", "down_limit"} <= set(expected.columns):
        suspended = (
            (pl.col("status") == "suspended").fill_null(False)
            & pl.col("up_limit").is_null()
            & pl.col("down_limit").is_null()
        )
        return expected.filter(~suspended)
    if dataset not in {"bars:1d", "bars:30m"}:
        return expected
    ohlc = [name for name in ("open", "high", "low", "close") if name in expected.columns]
    if len(ohlc) != 4:
        return expected
    return expected.filter(~pl.all_horizontal(pl.col(name).is_null() for name in ohlc))


def _l2_check(
    dataset: DatasetId,
    capability: DatasetCapability,
    expected: pl.DataFrame,
    got: pl.DataFrame,
) -> tuple[WindTunnelCheck, Difference | None]:
    key_columns = list(schema_for(dataset).primary_key)
    # ST is accepted only through the standalone st_status dataset.  A bar's
    # fused is_st column is a runtime convenience and is never evidence here.
    if dataset == "bars:1d" and "is_st" in expected.columns:
        expected = expected.drop("is_st")
    differences = compare_frames(dataset, expected, got, key_columns)
    rows, days = L2_MINIMUMS[dataset]
    coverage, missing_cases = _coverage(dataset, capability, expected, got)
    continuity_result = (
        _continuity_check(dataset, expected, got) if dataset == "adj_factor" else None
    )
    if continuity_result is not None:
        return continuity_result
    if differences:
        first = differences[0]
        return (
            WindTunnelCheck(
                check_id="L2.sample",
                layer="L2",
                dataset=dataset,
                required=True,
                status=STATUS_FAIL,
                message=(
                    f"{first.asset} {first.date} {first.field} "
                    f"期望 {first.expected} 实际 {first.got}"
                ),
                sample_size=got.height,
                details={
                    "differences": len(differences),
                    "hint": first.hint,
                    "difference_summary": summarize_differences(differences, got.height),
                },
            ),
            first,
        )
    gaps = missing_keys(_effective_missing_expected(dataset, expected), got, key_columns)
    reasons: list[str] = []
    if got.height < rows:
        reasons.append(f"样本行数 {got.height} < 下限 {rows}")
    if len(_sample_dates(expected)) < days:
        reasons.append(f"交易日数 {len(_sample_dates(expected))} < 下限 {days}")
    if missing_cases:
        reasons.append(f"缺少关键 case：{', '.join(missing_cases)}")
    if expected.is_empty():
        reasons.append("声明范围与样本集没有交集")
    if gaps and not reasons:
        reasons.append(f"{len(gaps)} 个样本键未被返回")
    if reasons:
        return (
            WindTunnelCheck(
                check_id="L2.sample",
                layer="L2",
                dataset=dataset,
                required=True,
                status=STATUS_INCONCLUSIVE,
                message="；".join(reasons),
                sample_size=got.height,
                details={"coverage": coverage.as_dict()},
            ),
            None,
        )
    return (
        WindTunnelCheck(
            check_id="L2.sample",
            layer="L2",
            dataset=dataset,
            required=True,
            status=STATUS_PASS,
            sample_size=got.height,
            details={"coverage": coverage.as_dict()},
        ),
        None,
    )


def _invariant_failures(dataset: DatasetId, frame: pl.DataFrame) -> list[str]:
    failures: list[str] = []
    if frame.is_empty():
        return failures
    columns = set(frame.columns)
    if {"high", "open", "close"} <= columns:
        bad = frame.filter(
            pl.col("high").is_not_null()
            & pl.col("open").is_not_null()
            & pl.col("close").is_not_null()
            & (pl.col("high") < pl.max_horizontal("open", "close"))
        )
        if not bad.is_empty():
            failures.append(f"high < max(open, close) 共 {bad.height} 行")
    if {"low", "open", "close"} <= columns:
        bad = frame.filter(
            pl.col("low").is_not_null()
            & pl.col("open").is_not_null()
            & pl.col("close").is_not_null()
            & (pl.col("low") > pl.min_horizontal("open", "close"))
        )
        if not bad.is_empty():
            failures.append(f"low > min(open, close) 共 {bad.height} 行")
    if {"adjust"} <= columns:
        bad = frame.filter(pl.col("adjust").is_not_null() & (pl.col("adjust") <= 0))
        if not bad.is_empty():
            failures.append(f"adjust <= 0 共 {bad.height} 行")
    if dataset == "limit_price" and {"up_limit", "down_limit"} <= columns:
        bad = frame.filter(
            pl.col("up_limit").is_not_null()
            & pl.col("down_limit").is_not_null()
            & (pl.col("down_limit") > pl.col("up_limit"))
        )
        if not bad.is_empty():
            failures.append(f"down_limit > up_limit 共 {bad.height} 行")
    return failures


def _l3_check(
    dataset: DatasetId,
    frame: pl.DataFrame,
    *,
    seed: str,
) -> WindTunnelCheck:
    del seed  # reserved: sampled dates come from the provider's own coverage
    failures = _invariant_failures(dataset, frame)
    if failures:
        return WindTunnelCheck(
            check_id="L3.invariants",
            layer="L3",
            dataset=dataset,
            required=True,
            status=STATUS_FAIL,
            message="；".join(failures),
            sample_size=frame.height,
        )
    return WindTunnelCheck(
        check_id="L3.invariants",
        layer="L3",
        dataset=dataset,
        required=True,
        status=STATUS_PASS,
        sample_size=frame.height,
    )


def compose_verdict(checks: list[WindTunnelCheck]) -> Verdict:
    """FAIL if any required check fails; INCONCLUSIVE if any required is unresolved."""
    if any(check.required and check.status == STATUS_FAIL for check in checks):
        return STATUS_FAIL
    if any(
        check.required and check.status in {STATUS_INCONCLUSIVE, STATUS_NOT_APPLICABLE}
        for check in checks
    ):
        return STATUS_INCONCLUSIVE
    if not checks:
        return STATUS_INCONCLUSIVE
    return STATUS_PASS


def _run_id(provider_id: str, fingerprint: str, now: dt.datetime) -> str:
    digest = hashlib.sha256(f"{provider_id}:{fingerprint}:{now.isoformat()}".encode()).hexdigest()
    return f"provider-{digest[:16]}"


def _provider_error_check(dataset: DatasetId, exc: ProviderError) -> WindTunnelCheck:
    code = classify(exc)
    status = STATUS_FAIL if code is ErrorCode.SCHEMA_MISMATCH else STATUS_INCONCLUSIVE
    return WindTunnelCheck(
        check_id="L1.contract",
        layer="L1",
        dataset=dataset,
        required=True,
        status=status,
        message=f"{code.value}: {exc}",
        details={"code": code.value},
    )


def advisory_st_check(check: WindTunnelCheck) -> WindTunnelCheck:
    """Make a declared ST mismatch advisory, but never turn missing evidence into PASS."""
    if check.status == STATUS_PASS:
        return replace(check, required=False)
    if check.status == STATUS_FAIL:
        return replace(check, required=False, status=STATUS_WARN)
    return replace(check, required=True)


def st_evidence_verified(checks: Iterable[WindTunnelCheck]) -> bool:
    """Return whether declared standalone ST evidence matched and passed."""
    st_checks = [check for check in checks if check.dataset == "st_status"]
    return bool(st_checks) and all(check.status == STATUS_PASS for check in st_checks)


#: Required multiplicative continuity of ``adj_factor`` over the sample window.
ADJ_FACTOR_CONTINUITY_TOLERANCE = 1e-4
ADJ_FACTOR_CONTINUITY_HINT = (
    "复权因子与基准样本在样本期内比值不恒定，疑似非累计乘性因子"
    "（单次事件因子/未累乘/倒数因子）；新 Provider 必须输出按日累计乘性复权因子"
)


def _continuity_ratios(expected: pl.DataFrame, got: pl.DataFrame) -> pl.DataFrame | None:
    if expected.is_empty() or got.is_empty():
        return None
    required = {"date", "asset", "adjust"}
    if not required <= set(expected.columns) or not required <= set(got.columns):
        return None
    keys = ["date", "asset"]
    left = expected.select(keys + ["adjust"]).rename({"adjust": "_old"})
    right = got.select(keys + ["adjust"]).rename({"adjust": "_new"})
    joined = left.join(right, on=keys, how="inner").drop_nulls(["date", "asset"])
    joined = joined.filter(
        (pl.col("_old") > 0)
        & (pl.col("_new") > 0)
        & pl.col("_old").is_finite()
        & pl.col("_new").is_finite()
    )
    if joined.is_empty():
        return None
    return joined.with_columns((pl.col("_new") / pl.col("_old")).alias("_ratio"))


def _asset_continuity_residual(part: pl.DataFrame) -> tuple[float, float]:
    """Return (median ratio, max |r(t)/median - 1|) for one asset."""
    sorted_ratio = part["_ratio"].sort()
    middle = part.height // 2
    if part.height % 2:
        median = float(cast(float, sorted_ratio[middle]))
    else:
        median = (
            float(cast(float, sorted_ratio[middle - 1])) + float(cast(float, sorted_ratio[middle]))
        ) / 2.0
    residual = float(cast(float, ((part["_ratio"] / median - 1.0).abs()).max()))
    return median, residual


def adj_factor_continuity(
    expected: pl.DataFrame, got: pl.DataFrame
) -> tuple[Difference | None, dict[str, Any]]:
    """Check ``r(t) = f_new(t) / f_old(t)`` is constant per asset over sample dates."""
    ratios = _continuity_ratios(expected, got)
    if ratios is None:
        return None, {}
    first_bad: Difference | None = None
    assets_checked = 0
    max_residual = 0.0
    for asset in sorted({str(value) for value in ratios["asset"].unique().to_list()}):
        part = ratios.filter(pl.col("asset") == asset).sort("date")
        if part.height == 0:
            continue
        assets_checked += 1
        median, residual = _asset_continuity_residual(part)
        max_residual = max(max_residual, residual)
        if residual <= ADJ_FACTOR_CONTINUITY_TOLERANCE:
            continue
        part = part.with_columns((pl.col("_ratio") / median - 1.0).abs().alias("_residual"))
        worst = part.sort("_residual", descending=True).row(0, named=True)
        if first_bad is None:
            first_bad = Difference(
                dataset="adj_factor",
                asset=asset,
                date=_time_key_for_diff(worst.get("date")),
                field="adjust",
                expected=float(worst["_old"]) * median,
                got=float(worst["_new"]),
                case=None,
                hint=ADJ_FACTOR_CONTINUITY_HINT,
            )
    return first_bad, {
        "assets_checked": assets_checked,
        "max_ratio_residual": max_residual,
        "tolerance": ADJ_FACTOR_CONTINUITY_TOLERANCE,
    }


def _time_key_for_diff(value: Any) -> str:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)


def _evaluation_result(
    dataset: DatasetId,
    checks: list[WindTunnelCheck],
    coverage: CoverageReport,
    first: Difference | None,
    *,
    pit: bool = True,
) -> tuple[list[WindTunnelCheck], CoverageReport, Difference | None]:
    if dataset != "st_status":
        return checks, coverage, first
    result = [advisory_st_check(check) for check in checks]
    if not pit:
        result.append(
            WindTunnelCheck(
                check_id="ST.pit",
                layer="L2",
                dataset="st_status",
                required=False,
                status=STATUS_WARN,
                message="ST 数据未声明 PIT：不会存储 ST；回测可能包含 ST 个股。",
                details={"code": "st_not_pit"},
            )
        )
    return result, coverage, None


def _unavailable_evaluation(
    dataset: DatasetId,
    capability: DatasetCapability,
    request: DatasetRequest,
    read: ReadCallable,
    reason: str,
) -> tuple[list[WindTunnelCheck], CoverageReport, Difference | None]:
    """Verify an optional dataset declared unavailable returns a legal empty frame."""
    try:
        frame = read(request)
    except ProviderError as exc:
        code = classify(exc)
        return (
            [
                WindTunnelCheck(
                    check_id="L1.contract",
                    layer="L1",
                    dataset=dataset,
                    required=True,
                    status=STATUS_FAIL,
                    message=(
                        f"{dataset} 已声明不可用（{reason}），但运行时报错：{code.value}: {exc}"
                    ),
                    details={"code": code.value, "unavailable_reason": reason},
                )
            ],
            CoverageReport(),
            None,
        )
    except Exception as exc:
        return (
            [
                WindTunnelCheck(
                    check_id="L1.contract",
                    layer="L1",
                    dataset=dataset,
                    required=True,
                    status=STATUS_FAIL,
                    message=(
                        f"{dataset} 已声明不可用（{reason}），调用方法抛异常："
                        f"{type(exc).__name__}: {exc}"
                    ),
                    details={"unavailable_reason": reason},
                )
            ],
            CoverageReport(),
            None,
        )
    if frame is None:
        frame = schema_for(dataset).empty()
    violations = validate_frame(dataset, frame)
    if violations:
        first = violations[0]
        return (
            [
                WindTunnelCheck(
                    check_id="L1.contract",
                    layer="L1",
                    dataset=dataset,
                    required=True,
                    status=STATUS_FAIL,
                    message=(
                        f"{dataset} 已声明不可用（{reason}），但返回的表不符合标准空表契约："
                        f"{first.field} {first.message}"
                    ),
                    details={"violations": [item.message for item in violations[:10]]},
                )
            ],
            CoverageReport(),
            None,
        )
    if not frame.is_empty():
        return (
            [
                WindTunnelCheck(
                    check_id="L1.contract",
                    layer="L1",
                    dataset=dataset,
                    required=True,
                    status=STATUS_FAIL,
                    message=(
                        f"{dataset} 已声明不可用（{reason}），却返回了 {frame.height} 行数据；"
                        "可用数据必须声明能力并交付真实数据通过风洞"
                    ),
                    sample_size=frame.height,
                    details={"unavailable_reason": reason},
                )
            ],
            CoverageReport(),
            None,
        )
    return (
        [
            WindTunnelCheck(
                check_id="L1.contract",
                layer="L1",
                dataset=dataset,
                required=False,
                status=STATUS_NOT_APPLICABLE,
                message=f"{dataset} 数据源不可用，已校验返回标准空表：{reason}",
                sample_size=0,
                details={"unavailable_reason": reason, "code": "unavailable"},
            )
        ],
        CoverageReport(),
        None,
    )


def evaluate_provider(
    *,
    provider_id: str,
    capability: DatasetCapability,
    request: DatasetRequest,
    read: ReadCallable,
    samples: SampleManifest,
    sample_frames: dict[DatasetId, pl.DataFrame],
    unavailable_reason: str | None = None,
) -> tuple[list[WindTunnelCheck], CoverageReport, Difference | None]:
    """Run L1/L2/L3 for one declared dataset capability."""
    dataset = capability.dataset
    if unavailable_reason is not None:
        if dataset not in OPTIONAL_DATASETS:
            return (
                [
                    WindTunnelCheck(
                        check_id="L1.contract",
                        layer="L1",
                        dataset=dataset,
                        required=True,
                        status=STATUS_FAIL,
                        message=f"必需数据集 {dataset} 不允许以 unavailable_reasons 跳过接入",
                        details={"unavailable_reason": unavailable_reason},
                    )
                ],
                CoverageReport(),
                None,
            )
        return _unavailable_evaluation(dataset, capability, request, read, unavailable_reason)
    scoped = replace(capability, markets=tuple(request.markets)) if request.markets else capability
    try:
        frame = read(request)
    except ProviderError as exc:
        return _evaluation_result(
            dataset,
            [_provider_error_check(dataset, exc)],
            CoverageReport(),
            None,
            pit=capability.pit,
        )
    if frame is None:
        frame = pl.DataFrame()
    l1 = _l1_check(dataset, frame)
    if l1.status == STATUS_FAIL:
        return _evaluation_result(dataset, [l1], CoverageReport(), None, pit=capability.pit)
    return _evaluate_scoped(
        dataset=dataset,
        scoped=scoped,
        request=request,
        frame=frame,
        l1=l1,
        provider_id=provider_id,
        samples=samples,
        sample_frames=sample_frames,
        pit=capability.pit,
    )


def _evaluate_scoped(
    *,
    dataset: DatasetId,
    scoped: DatasetCapability,
    request: DatasetRequest,
    frame: pl.DataFrame,
    l1: WindTunnelCheck,
    provider_id: str,
    samples: SampleManifest,
    sample_frames: dict[DatasetId, pl.DataFrame],
    pit: bool,
) -> tuple[list[WindTunnelCheck], CoverageReport, Difference | None]:
    # The expected side must be scoped to the *requested* market/asset/date
    # slice, not to every market the capability declares; otherwise a per-market
    # request looks like the provider dropped every other market's rows.
    expected = sample_scope_for(scoped, request, sample_frames)
    l2, first = _l2_check(dataset, scoped, expected, frame)
    l3 = _l3_check(dataset, frame, seed=f"{provider_id}:{samples.sample_version}")
    return _evaluation_result(
        dataset,
        [l1, l2, l3],
        _coverage(dataset, scoped, expected, frame)[0],
        first,
        pit=pit,
    )


def evaluate_minute_daily_check(daily: pl.DataFrame, minute: pl.DataFrame) -> WindTunnelCheck:
    """Compare 30m bars against daily bars under D-42 tolerances (non-blocking WARN)."""
    from quantide.data.datasets.consistency import check_minute_daily_consistency

    report = check_minute_daily_consistency(daily, minute, source="wind_tunnel")
    status = STATUS_WARN if report.has_differences else STATUS_PASS
    return WindTunnelCheck(
        check_id="L3.minute_daily_consistency",
        layer="L3",
        dataset="bars:30m",
        required=False,
        status=status,
        message=report.rule_summary,
        sample_size=report.comparable_days,
        details=report.as_dict(),
    )


def missing_core_datasets(capabilities: tuple[DatasetCapability, ...]) -> tuple[DatasetId, ...]:
    """Report which core datasets the enabled provider set does not cover."""
    covered = {capability.dataset for capability in capabilities}
    return tuple(dataset for dataset in CORE_DATASETS if dataset not in covered)
