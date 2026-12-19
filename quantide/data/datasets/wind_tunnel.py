"""Data wind tunnel: L1 contract, L2 sample comparison, L3 invariants.

The verdict follows the story: PASS / FAIL / INCONCLUSIVE / STALE / UNVERIFIED.
Budget or timeout exhaustion is INCONCLUSIVE; a genuine contract or sample
mismatch is FAIL.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol

import polars as pl

from quantide.data.datasets.compare import Difference, compare_frames, missing_keys
from quantide.data.datasets.errors import ErrorCode, ProviderError, classify
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest, capability_payload
from quantide.data.datasets.samples import SampleManifest
from quantide.data.datasets.schema import (
    CORE_DATASETS,
    DatasetId,
    normalize_market,
    schema_for,
)
from quantide.data.datasets.static_scan import SCAN_VERSION
from quantide.data.datasets.validation import Violation, validate_frame

#: Include ``SCAN_VERSION`` so tightening static-scan rules invalidates old PASS verdicts.
CHECKER_VERSION = f"1.1.0+scan-{SCAN_VERSION}"

#: Per-dataset minimum rows and distinct trading days for a PASS-eligible L2.
L2_MINIMUMS: dict[DatasetId, tuple[int, int]] = {
    "calendar": (30, 3),
    "security_list": (20, 0),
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


def _intersect(sample: pl.DataFrame, capability: DatasetCapability) -> pl.DataFrame:
    if sample.is_empty() or "date" not in sample.columns:
        return sample
    start, end = _declared_dates(capability)
    frame = sample
    if start is not None:
        frame = frame.filter(pl.col("date").cast(pl.Date) >= start)
    if end is not None:
        frame = frame.filter(pl.col("date").cast(pl.Date) <= end)
    return frame


def _market_filter(sample: pl.DataFrame, capability: DatasetCapability) -> pl.DataFrame:
    markets = capability.normalized_markets()
    if not markets or sample.is_empty():
        return sample
    if "asset" in sample.columns:
        suffixes = pl.col("asset").str.to_uppercase().str.split(".").list.last()
        return sample.filter(suffixes.is_in(sorted(markets)))
    if "exchange" in sample.columns:
        from quantide.data.datasets.schema import exchange_for_market

        exchanges = [exchange_for_market(market) for market in sorted(markets)]
        return sample.filter(pl.col("exchange").is_in(exchanges))
    return sample


def _sec_type_filter(sample: pl.DataFrame, capability: DatasetCapability) -> pl.DataFrame:
    """Keep only sample rows whose ``sec_type`` the capability declares."""
    if (
        sample.is_empty()
        or "sec_type" not in sample.columns
        or capability.dataset not in {"bars:1d", "bars:30m"}
    ):
        return sample
    allowed = list(capability.sec_types or ("stock",))
    return sample.filter(pl.col("sec_type").is_in(allowed))


def sample_scope_for(
    capability: DatasetCapability,
    request: DatasetRequest,
    sample_frames: dict[DatasetId, pl.DataFrame],
) -> pl.DataFrame:
    """Return expected sample rows for one request, without sample-only metadata.

    The slice honours the request's market, asset and date window and the
    capability's ``sec_types``.  ``sec_type`` is dropped for bar datasets so it
    stays a selection key rather than a compared field; ``security_list`` keeps
    it because there it is part of the published contract.
    """
    dataset = capability.dataset
    scope = _request_scope(capability, request)
    sample = sample_frames.get(dataset, pl.DataFrame())
    expected = _sec_type_filter(_market_filter(_intersect(sample, scope), scope), capability)
    if not expected.is_empty() and request.assets and "asset" in expected.columns:
        expected = expected.filter(pl.col("asset").is_in(list(request.assets)))
    if dataset in {"bars:1d", "bars:30m"} and "sec_type" in expected.columns:
        expected = expected.drop("sec_type")
    return expected


def _request_scope(capability: DatasetCapability, request: DatasetRequest) -> DatasetCapability:
    """Narrow the capability to the markets this request actually asked for."""
    if not request.markets:
        return capability
    requested = tuple(normalize_market(market) for market in request.markets)
    return DatasetCapability(
        dataset=capability.dataset,
        markets=requested,
        sec_types=capability.sec_types,
        interval=capability.interval,
        start=request.start if request.start is not None else capability.start,
        end=request.end if request.end is not None else capability.end,
        fields=capability.fields,
        units=capability.units,
        timezone=capability.timezone,
        pit=capability.pit,
        rate_limit=capability.rate_limit,
        permission=capability.permission,
    )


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


def _l2_check(
    dataset: DatasetId,
    capability: DatasetCapability,
    expected: pl.DataFrame,
    got: pl.DataFrame,
) -> tuple[WindTunnelCheck, Difference | None]:
    key_columns = list(schema_for(dataset).primary_key)
    differences = compare_frames(dataset, expected, got, key_columns)
    rows, days = L2_MINIMUMS[dataset]
    coverage, missing_cases = _coverage(dataset, capability, expected, got)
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
                },
            ),
            first,
        )
    # External endpoints omit suspended days outright, so a missing suspended
    # row is normal; a returned suspended row is still compared normally.
    missing_expected = expected
    if dataset in {"bars:1d", "bars:30m"} and "price_status" in expected.columns:
        missing_expected = expected.filter(pl.col("price_status").fill_null("") != "suspended")
    gaps = missing_keys(missing_expected, got, key_columns)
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


def evaluate_provider(
    *,
    provider_id: str,
    capability: DatasetCapability,
    request: DatasetRequest,
    read: ReadCallable,
    samples: SampleManifest,
    sample_frames: dict[DatasetId, pl.DataFrame],
) -> tuple[list[WindTunnelCheck], CoverageReport, Difference | None]:
    """Run L1/L2/L3 for one declared dataset capability."""
    dataset = capability.dataset
    try:
        frame = read(request)
    except ProviderError as exc:
        return [_provider_error_check(dataset, exc)], CoverageReport(), None
    if frame is None:
        frame = pl.DataFrame()
    l1 = _l1_check(dataset, frame)
    if l1.status == STATUS_FAIL:
        return [l1], CoverageReport(), None
    # The expected side must be scoped to the *requested* market/asset/date
    # slice, not to every market the capability declares; otherwise a per-market
    # request looks like the provider dropped every other market's rows.
    expected = sample_scope_for(capability, request, sample_frames)
    l2, first = _l2_check(dataset, capability, expected, frame)
    l3 = _l3_check(dataset, frame, seed=f"{provider_id}:{samples.sample_version}")
    return [l1, l2, l3], _coverage(dataset, capability, expected, frame)[0], first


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
