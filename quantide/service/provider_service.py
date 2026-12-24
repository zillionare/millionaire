"""Shared provider service: check, register, enable and report.

The CLI and the web data-source page call these functions so both surfaces
write the same registry and apply the same gate. By default the provider is
imported and read only in the controlled child; parent processes consume plain
report and metadata.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from quantide.data.datasets.compare import Difference
from quantide.data.datasets.discovery import (
    LoadedProvider,
    ProviderDiscovery,
    ProviderMetadata,
    ProviderMetadataDiscovery,
    SkippedProviderEntry,
    SkippedProviderReason,
    capability_dict,
    checkout_rejection,
    discover_providers,
    provider_metadata,
)
from quantide.data.datasets.errors import (
    BudgetExceededError,
    EmptyResponseError,
    ErrorCode,
    InvalidCredentialError,
    NetworkError,
    NoPermissionError,
    NotSupportedError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitedError,
    SchemaMismatchError,
    classify,
)
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.provider_env import missing_environment
from quantide.data.datasets.registry import (
    USABLE_STATUSES,
    ProviderRegistryError,
    currentness_reason,
    enable_provider,
    load_registry,
    provider_dir,
    record_check,
    sample_gate,
    source_hash_for,
    stale_reason,
)
from quantide.data.datasets.samples import SampleManifest, load_manifest, read_sample
from quantide.data.datasets.schema import DatasetId, exchange_for_market, normalize_market
from quantide.data.datasets.scope import read_sample_window
from quantide.data.datasets.scope import requests_for as _scope_requests_for
from quantide.data.datasets.wind_tunnel import (
    CHECKER_VERSION,
    CoverageReport,
    ProviderWindTunnelReport,
    Status,
    WindTunnelCheck,
    compose_verdict,
    evaluate_provider,
    provider_fingerprint,
    st_evidence_verified,
)
from quantide.service.cli_exit import STATUS_EXIT


@dataclass(frozen=True)
class CheckOutcome:
    """One provider's wind-tunnel report plus the exit code it implies."""

    report: ProviderWindTunnelReport
    exit_code: int

    @property
    def status(self) -> Status:
        return self.report.status

    def as_dict(self) -> dict[str, Any]:
        return self.report.as_dict()


def _resolve(provider_id_or_path: str, discovery: ProviderDiscovery) -> LoadedProvider:
    provider = discovery.get(provider_id_or_path)
    if provider is not None:
        return provider
    candidate = Path(provider_id_or_path).expanduser()
    if candidate.suffix == ".py" and candidate.is_file():
        from quantide.data.datasets.discovery import load_provider
        from quantide.data.datasets.registry import source_hash_for

        return load_provider(candidate, source_hash_for(candidate))
    raise ProviderRegistryError(f"找不到 Provider：{provider_id_or_path}")


def _requests_for(
    capability: DatasetCapability, sample_frames: dict[DatasetId, Any]
) -> list[DatasetRequest]:
    """One request per declared market, carrying the sample assets and window."""
    return _scope_requests_for(capability, sample_frames)


def _merge_coverage(items: list[CoverageReport]) -> CoverageReport:
    if not items:
        return CoverageReport()
    seen = sorted({case for item in items for case in item.cases_seen})
    missing = sorted({case for item in items for case in item.cases_missing})
    declared: dict[str, tuple[str | None, str | None]] = {}
    for item in items:
        declared.update(item.declared_range)
    starts = [item.compared_start for item in items if item.compared_start]
    ends = [item.compared_end for item in items if item.compared_end]
    return CoverageReport(
        compared_start=min(starts) if starts else None,
        compared_end=max(ends) if ends else None,
        rows_compared=sum(item.rows_compared for item in items),
        days_compared=max((item.days_compared for item in items), default=0),
        cases_seen=tuple(seen),
        cases_missing=tuple(missing),
        declared_range=declared,
    )


def _sample_frames() -> dict[DatasetId, Any]:
    from quantide.data.datasets.schema import ALL_DATASETS

    return {dataset: read_sample(dataset) for dataset in ALL_DATASETS}


def _append_minute_daily_check(
    checks: list[WindTunnelCheck],
    provider: LoadedProvider,
    captured: dict[str, list[Any]],
) -> None:
    import polars as pl

    from quantide.data.datasets.wind_tunnel import evaluate_minute_daily_check

    declared = {cap.dataset for cap in provider.capabilities}
    if {"bars:1d", "bars:30m"} <= declared and captured["bars:1d"] and captured["bars:30m"]:
        daily_df = pl.concat(captured["bars:1d"], how="diagonal_relaxed")
        minute_df = pl.concat(captured["bars:30m"], how="diagonal_relaxed")
        checks.append(evaluate_minute_daily_check(daily_df, minute_df))


def _missing_environment_checks(
    provider: LoadedProvider, missing: tuple[str, ...]
) -> list[WindTunnelCheck]:
    message = "缺少环境变量 " + "、".join(missing)
    return [
        WindTunnelCheck(
            check_id="ENV.requirements",
            layer="L1",
            dataset=capability.dataset,
            required=True,
            status=Status.INCONCLUSIVE,
            message=message,
            details={"code": "missing_env", "missing": list(missing)},
        )
        for capability in provider.capabilities
    ]


def _run_checks(
    provider: LoadedProvider, manifest: SampleManifest
) -> tuple[list[WindTunnelCheck], CoverageReport, Any]:
    missing = missing_environment(provider.env_requirements)
    if missing:
        return _missing_environment_checks(provider, missing), CoverageReport(), None
    ports = provider.ports()
    frames = _sample_frames()
    captured: dict[str, list[Any]] = {"bars:1d": [], "bars:30m": []}

    def _recording_read(request: DatasetRequest) -> Any:
        frame = read_sample_window(ports.read, request, frames.get("st_status"))
        if request.dataset in captured and frame is not None and not frame.is_empty():
            captured[request.dataset].append(frame)
        return frame

    from quantide.data.datasets.ports import effective_capabilities

    results = [
        evaluate_provider(
            provider_id=provider.provider_id,
            capability=capability,
            request=request,
            read=_recording_read,
            samples=manifest,
            sample_frames=frames,
            unavailable_reason=provider.unavailable_reason(capability.dataset),
        )
        for capability in effective_capabilities(
            provider.capabilities, provider.unavailable_reasons
        )
        for request in _requests_for(capability, frames)
    ]
    checks = [check for item in results for check in item[0]]
    coverages = [item[1] for item in results]
    first = next((item[2] for item in results if item[2] is not None), None)
    _append_st_warning(checks, provider)
    _append_minute_daily_check(checks, provider, captured)
    return checks, _merge_coverage(coverages), first


def _append_st_warning(checks: list[WindTunnelCheck], provider: LoadedProvider) -> None:
    st_declared = any(capability.dataset == "st_status" for capability in provider.capabilities)
    if st_declared and provider.unavailable_reason("st_status") is None:
        return
    checks.append(
        WindTunnelCheck(
            check_id="ST.optional",
            layer="L2",
            dataset="st_status",
            required=False,
            status=Status.WARN,
            message=(
                "未声明独立 st_status（PIT 历史 ST）：不会存储 ST；"
                "is_st=NULL 按非 ST 处理，回测可能包含 ST 个股。"
            ),
        )
    )


def _run_id(provider_id: str, fingerprint: str, now: dt.datetime) -> str:
    digest = hashlib.sha256(f"{provider_id}:{fingerprint}:{now.isoformat()}".encode()).hexdigest()
    return f"provider-{digest[:16]}"


def _static_scan_checks(provider: LoadedProvider) -> list[WindTunnelCheck]:
    """Reject a provider that hard-codes the answer key before it runs."""
    from quantide.data.datasets.static_scan import scan_file

    result = scan_file(provider.path)
    if result.ok:
        return []
    first = result.findings[0]
    return [
        WindTunnelCheck(
            check_id="L0.static",
            layer="L1",
            dataset=provider.capabilities[0].dataset,
            required=True,
            status=Status.FAIL,
            message=f"{first.code}: {first.message}",
            details={"findings": [item.as_dict() for item in result.findings]},
        )
    ]


def check_provider(
    provider_id_or_path: str,
    *,
    directory: str | Path | None = None,
    now: dt.datetime | None = None,
    isolated: bool = True,
) -> CheckOutcome:
    """Run L1/L2/L3 and build a fingerprinted report; does not persist.

    By default the provider import, the reads and the static scan all happen in
    a controlled child, so neither the CLI nor the web process ever loads user
    code. ``isolated=False`` exists only for callers that already run inside
    their own controlled worker (the workbench) and must not nest another child.
    ``now`` applies to the in-process path; the child stamps its own report.
    A missing provider is reported by the child, not by a parent-side import.
    """
    if isolated:
        return _isolated_check(provider_id_or_path, directory=directory)[0]
    return _check_in_process(provider_id_or_path, directory=directory, now=now)[0]


def _check_in_process(
    provider_id_or_path: str,
    *,
    directory: str | Path | None = None,
    now: dt.datetime | None = None,
) -> tuple[CheckOutcome, LoadedProvider]:
    """Run the tunnel in-process for the controlled child or an existing worker."""
    discovery = discover_providers(directory)
    provider = _resolve(provider_id_or_path, discovery)
    manifest = load_manifest()
    checks = _static_scan_checks(provider)
    if checks:
        outcome = _report_outcome(provider, manifest, checks, CoverageReport(), None, now)
        return outcome, provider
    checks, coverage, first = _run_checks(provider, manifest)
    return _report_outcome(provider, manifest, checks, coverage, first, now), provider


def _isolated_check(
    provider_id_or_path: str, *, directory: str | Path | None
) -> tuple[CheckOutcome, ProviderMetadata | None]:
    """Run the tunnel in a controlled child and rebuild plain parent-side data."""
    from quantide.service.provider_runner import run_provider_check

    target, child_directory = _isolated_target(provider_id_or_path, directory)
    outcome = run_provider_check(target, directory=child_directory)
    if not outcome.ok:
        raise ProviderError(f"Provider 风洞未能在受控子进程完成：{outcome.error or outcome.status}")
    payload = dict(outcome.value or {})
    if payload.get("status") == "error":
        raise _child_error(payload)
    checked = _outcome_from_report(dict(payload.get("report") or {}))
    metadata = payload.get("metadata")
    return checked, ProviderMetadata.from_payload(dict(metadata)) if metadata else None


#: Map a child-reported diagnostic code back to the exception the CLI already maps.
_CHILD_ERRORS: dict[str, type[ProviderError]] = {
    ErrorCode.NOT_SUPPORTED.value: NotSupportedError,
    ErrorCode.SCHEMA_MISMATCH.value: SchemaMismatchError,
    ErrorCode.NO_PERMISSION.value: NoPermissionError,
    ErrorCode.INVALID_CREDENTIAL.value: InvalidCredentialError,
    ErrorCode.RATE_LIMITED.value: RateLimitedError,
    ErrorCode.NETWORK_ERROR.value: NetworkError,
    ErrorCode.EMPTY_RESPONSE.value: EmptyResponseError,
    ErrorCode.TIMEOUT.value: ProviderTimeoutError,
    ErrorCode.BUDGET_EXCEEDED.value: BudgetExceededError,
}


def _child_error(payload: dict[str, Any]) -> Exception:
    """Rebuild the classified refusal the child reported, never a traceback."""
    message = str(payload.get("message") or "Provider 风洞子进程拒绝了请求")
    code = str(payload.get("code") or "")
    if code == "invalid_request":
        return ValueError(message)
    factory = _CHILD_ERRORS.get(code, ProviderError)
    return factory(message)


def _isolated_target(provider_id_or_path: str, directory: str | Path | None) -> tuple[str, str]:
    """Resolve the child's scan root without importing provider code in this process."""
    candidate = Path(provider_id_or_path).expanduser()
    if candidate.suffix == ".py":
        path = candidate.resolve()
        return str(path), str(path.parent)
    return provider_id_or_path, str(provider_dir(directory))


def _report_outcome(
    provider: LoadedProvider,
    manifest: Any,
    checks: list[WindTunnelCheck],
    coverage: CoverageReport,
    first: Any,
    now: dt.datetime | None,
) -> CheckOutcome:
    """Fingerprint the inputs and compose the verdict into a report."""
    verdict = compose_verdict(checks)
    fingerprint = provider_fingerprint(
        source_hash=provider.source_hash,
        capabilities=provider.capabilities,
        sample_version=manifest.sample_version,
        sample_digest=manifest.sample_digest,
        checker_version=CHECKER_VERSION,
    )
    st_verified = st_evidence_verified(checks)
    stamp = now or dt.datetime.now(dt.UTC)
    report = ProviderWindTunnelReport(
        run_id=_run_id(provider.provider_id, fingerprint, stamp),
        provider_id=provider.provider_id,
        status=verdict,
        fingerprint=fingerprint,
        sample_version=manifest.sample_version,
        checker_version=CHECKER_VERSION,
        coverage=coverage,
        checks=tuple(checks),
        first_difference=first,
        generated_at=stamp.isoformat(),
        st_verified=st_verified,
    )
    return CheckOutcome(report=report, exit_code=STATUS_EXIT[verdict])


def _outcome_from_report(payload: dict[str, Any]) -> CheckOutcome:
    """Rebuild a CheckOutcome from the plain dict the child returned.

    ``first_difference`` is part of the contract: dropping it would replace the
    actionable diagnostic with an empty one, so it round-trips field by field.
    """
    from quantide.data.datasets.wind_tunnel import ProviderWindTunnelReport

    status = Status(str(payload["status"]))
    difference = payload.get("first_difference")
    report = ProviderWindTunnelReport(
        run_id=str(payload.get("run_id") or ""),
        provider_id=str(payload.get("provider_id") or ""),
        status=status,
        fingerprint=str(payload.get("fingerprint") or ""),
        sample_version=str(payload.get("sample_version") or ""),
        checker_version=str(payload.get("checker_version") or ""),
        coverage=CoverageReport(**dict(payload.get("coverage") or {})),
        checks=tuple(
            WindTunnelCheck(
                check_id=str(item.get("check_id") or ""),
                layer=cast(Any, str(item.get("layer") or "L1")),
                dataset=cast(Any, str(item.get("dataset") or "")),
                required=bool(item.get("required")),
                status=Status(str(item.get("status") or Status.INCONCLUSIVE.value)),
                message=str(item.get("message") or ""),
                sample_size=item.get("sample_size"),
                details=dict(item.get("details") or {}),
            )
            for item in payload.get("checks") or []
        ),
        first_difference=_difference_from_payload(difference),
        generated_at=str(payload.get("generated_at") or ""),
        st_verified=bool(payload.get("st_verified")),
    )
    return CheckOutcome(report=report, exit_code=STATUS_EXIT[status])


def _difference_from_payload(payload: Any) -> Difference | None:
    """Rebuild the first sample mismatch the child reported, if any."""
    if not isinstance(payload, dict):
        return None
    dataset = str(payload.get("dataset") or "")
    if not dataset:
        return None
    return Difference(
        dataset=cast(DatasetId, dataset),
        asset=str(payload.get("asset") or ""),
        date=str(payload.get("date") or ""),
        field=str(payload.get("field") or ""),
        expected=payload.get("expected"),
        got=payload.get("got"),
        case=payload.get("case"),
        hint=payload.get("hint"),
    )


def accept_provider_differences(
    provider_id: str,
    *,
    directory: str | Path | None = None,
    now: dt.datetime | None = None,
    isolated: bool = True,
) -> CheckOutcome:
    """Accept a FAIL verdict that contains only minor volume/amount rounding diffs.

    A human-only action: re-runs (or reuses the isolated) wind tunnel, strictly
    requires all L1/L3 checks to PASS with no INCONCLUSIVE/missing checks, at
    least one L2 difference and every L2 difference flagged ``minor_only``, then
    persists ``status="ACCEPTED"`` bound to the exact report fingerprint so any
    source/capability/sample/checker change immediately becomes STALE.
    """
    outcome, metadata = _accept_check(provider_id, directory=directory, now=now, isolated=isolated)
    summary = _require_minor_only(outcome)
    metadata = _require_accept_metadata(metadata)
    sample_version, sample_digest, checker_version, problem = sample_gate()
    if problem is not None:
        raise ProviderError(problem)
    current = provider_fingerprint(
        source_hash=metadata.source_hash,
        capabilities=metadata.capabilities,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
    )
    if current != outcome.report.fingerprint:
        raise ProviderError(
            "Provider 源码或样本集在检查期间发生变化，旧结论不能作为新证据；请重新检查"
        )
    accepted = {
        "fingerprint": current,
        "accepted_at": (now or dt.datetime.now(dt.UTC)).isoformat(),
        "summary": summary,
    }
    try:
        record_check(
            provider_id=metadata.provider_id,
            version=metadata.version,
            source_hash=metadata.source_hash,
            sample_version=sample_version,
            sample_digest=sample_digest,
            checker_version=checker_version,
            fingerprint=current,
            status="ACCEPTED",
            capabilities=metadata.capabilities,
            source_path=Path(metadata.path),
            expect_current_sample=True,
            now=now,
            accepted_differences=accepted,
            st_verified=outcome.report.st_verified,
        )
    except ProviderRegistryError as exc:
        raise ProviderError(str(exc)) from exc
    return outcome


def _accept_check(
    provider_id: str,
    *,
    directory: str | Path | None,
    now: dt.datetime | None,
    isolated: bool,
) -> tuple[CheckOutcome, Any]:
    if isolated:
        return _isolated_check(provider_id, directory=directory)
    outcome, provider = _check_in_process(provider_id, directory=directory, now=now)
    return outcome, provider_metadata(provider)


def _validate_accept_checks(checks: tuple[WindTunnelCheck, ...]) -> list[dict[str, Any]]:
    """Return L2 difference summaries when only minor L2 diffs remain, else raise."""
    l2_fail = [check for check in checks if check.layer == "L2" and check.status is Status.FAIL]
    unresolved = [
        check
        for check in checks
        if check.required and check.status not in {Status.PASS, Status.FAIL}
    ]
    blocking = [
        check
        for check in checks
        if check.layer in {"L1", "L3"} and check.required and check.status is not Status.PASS
    ]
    if unresolved or blocking or not l2_fail:
        raise ProviderRegistryError(
            "只有 L1/L3 全部 PASS 且仅存在轻微 L2 成交量/成交额取整差异时才可接受；"
            "当前报告不满足条件，请先修正 Provider 并重新检查"
        )
    summaries: list[dict[str, Any]] = []
    for check in l2_fail:
        summary = dict(check.details.get("difference_summary") or {})
        if not summary:
            raise ProviderRegistryError(
                "L2 差异缺少结构化摘要（difference_summary），无法确认是否仅为轻微取整差异"
            )
        if summary.get("minor_only") is not True:
            raise ProviderRegistryError(
                "L2 差异不满足轻微取整条件（需仅为成交量/成交额有限正数差异、"
                "最大相对误差 ≤ 0.1% 且差异占比 ≤ 2%），已拒绝接受"
            )
        summaries.append(summary)
    return summaries


def _summary_max_rel(summaries: list[dict[str, Any]]) -> float:
    values = [
        float(bucket["max_rel_diff"])
        for item in summaries
        for bucket in (item.get("fields") or {}).values()
        if isinstance(bucket, dict) and bucket.get("max_rel_diff") is not None
    ]
    return max(values, default=0.0)


def _require_minor_only(outcome: CheckOutcome) -> dict[str, Any]:
    """Validate the report strictly: only minor L2 differences, L1/L3 PASS."""
    summaries = _validate_accept_checks(outcome.report.checks)
    diff_count = sum(int(item.get("diff_count") or 0) for item in summaries)
    rows = max((int(item.get("rows_compared") or 0) for item in summaries), default=0)
    if diff_count <= 0:
        raise ProviderRegistryError("没有可接受的 L2 差异")
    return {
        "minor_only": True,
        "diff_count": diff_count,
        "rows_compared": rows,
        "diff_ratio": (diff_count / rows) if rows else 0.0,
        "max_rel_diff": _summary_max_rel(summaries),
        "checks": summaries,
    }


def _require_accept_metadata(metadata: Any) -> Any:
    if (
        metadata is None
        or not metadata.capabilities
        or not metadata.source_hash
        or not metadata.path
    ):
        raise ProviderError("Provider 风洞未返回可验证的声明元数据，已拒绝接受；请重新检查")
    return metadata


def register_provider(
    provider_id: str,
    *,
    directory: str | Path | None = None,
    now: dt.datetime | None = None,
    isolated: bool = True,
) -> CheckOutcome:
    """Re-check in a child and persist only when the current fingerprint is PASS.

    The parent consumes the child's plain report and metadata; it never imports
    the provider. Registration still re-verifies the source bytes and sample
    evidence under the registry lock, so a change between the tunnel run and the
    write is refused instead of being recorded as current evidence.
    ``isolated=False`` is only for a caller that already runs in its own
    controlled worker (the workbench) and must not nest another child.
    """
    if isolated:
        outcome, metadata = _isolated_check(provider_id, directory=directory)
    else:
        outcome, provider = _check_in_process(provider_id, directory=directory, now=now)
        metadata = provider_metadata(provider)
    if outcome.status is not Status.PASS:
        return outcome
    if (
        metadata is None
        or not metadata.capabilities
        or not metadata.source_hash
        or not metadata.path
    ):
        raise ProviderError(
            "Provider 风洞未返回可验证的声明元数据，已拒绝注册；请重新 check/register"
        )
    sample_version, sample_digest, checker_version, problem = sample_gate()
    if problem is not None:
        raise ProviderError(problem)
    # Re-fingerprint with the current sample evidence. The source bytes are
    # re-hashed again under the registry lock by ``record_check`` below, so an
    # edit during the child run cannot be recorded as evidence for new bytes.
    current = provider_fingerprint(
        source_hash=metadata.source_hash,
        capabilities=metadata.capabilities,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
    )
    if current != outcome.report.fingerprint:
        raise ProviderError(
            "Provider 源码或样本集在检查期间发生变化，旧结论不能作为新证据；请重新 check/register"
        )
    try:
        record_check(
            provider_id=metadata.provider_id,
            version=metadata.version,
            source_hash=metadata.source_hash,
            sample_version=sample_version,
            sample_digest=sample_digest,
            checker_version=checker_version,
            fingerprint=current,
            status=outcome.status.value,
            capabilities=metadata.capabilities,
            source_path=Path(metadata.path),
            expect_current_sample=True,
            now=now,
            st_verified=outcome.report.st_verified,
        )
    except ProviderRegistryError as exc:
        # The registry lock re-hashed the source/samples and found them moved
        # after the child run: that is fresh STALE evidence, not a contract bug.
        raise ProviderError(str(exc)) from exc
    return outcome


def enable_with_consistency(
    provider_id: str,
    *,
    dataset: DatasetId,
    market: str,
    interval: str | None,
    directory: str | Path | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Enable a provider and run local 30m-vs-1d consistency check for bar datasets."""
    _validate_interval(dataset, interval)
    fingerprint = _require_current_pass(provider_id, directory)
    key = enable_provider(
        provider_id,
        dataset=dataset,
        market=market,
        interval=interval,
        expected_fingerprint=fingerprint,
    )
    consistency: dict[str, Any] | None = None
    if dataset in {"bars:1d", "bars:30m"}:
        from quantide.data.datasets.consistency import run_and_persist_local_consistency

        report = run_and_persist_local_consistency(source="enable")
        if report is not None:
            consistency = report.as_dict()
    return key, consistency


def enable(
    provider_id: str,
    *,
    dataset: DatasetId,
    market: str,
    interval: str | None,
    directory: str | Path | None = None,
) -> str:
    """Enable a registered provider only while its current fingerprint is PASS."""
    key, _ = enable_with_consistency(
        provider_id,
        dataset=dataset,
        market=market,
        interval=interval,
        directory=directory,
    )
    return key


def _declared_metadata(
    directory: str | Path | None,
) -> ProviderMetadataDiscovery | None:
    """Discover declarations in a controlled child, or ``None`` if it failed.

    The web process must not import provider code, so this is the only way it
    can see a declaration that changed without touching the source bytes (for
    example a capability read from the environment at import time).
    """
    from quantide.service.provider_runner import run_provider_discovery

    try:
        root = provider_dir(directory)
    except ValueError:
        return None
    if not root.is_dir():
        return None
    outcome = run_provider_discovery(root)
    if not outcome.ok:
        return None
    return ProviderMetadataDiscovery.from_payload(dict(outcome.value or {}))


def _capabilities_now(
    provider_id: str,
    directory: str | Path | None,
    *,
    source_hash: str,
) -> tuple[DatasetCapability, ...]:
    """Return the declarations the provider publishes today, or refuse.

    There is deliberately no fallback to the persisted declaration: identical
    source bytes can declare different capabilities at import time, so only a
    live declaration can prove the current fingerprint. A failed, timed-out or
    empty discovery is a refusal, not evidence.
    """
    discovery = _declared_metadata(directory)
    if discovery is None:
        raise ProviderRegistryError(
            f"Provider {provider_id} 的当前声明无法确认（受控发现失败或不可用），已拒绝启用；"
            "请确认 Provider 可正常导入后重新 check/register"
        )
    for provider in discovery.providers:
        if provider.provider_id == provider_id:
            if provider.source_hash != source_hash:
                raise ProviderRegistryError(
                    f"Provider {provider_id} 的结论已过期（STALE）："
                    "受控发现报告的源码与当前文件不一致；请先重新 check/register"
                )
            return provider.capabilities
    raise ProviderRegistryError(
        f"Provider {provider_id} 的当前声明无法确认（受控发现未返回该 Provider），已拒绝启用；"
        "请确认 Provider 可正常导入后重新 check/register"
    )


def _require_current_pass(provider_id: str, directory: str | Path | None) -> str | None:
    """Refuse STALE or otherwise non-current records before writing the registry.

    The stored status alone is not enough: source bytes, the complete declared
    capability set, the sample version and its verified digest, and the checker
    version all participate in the fingerprint. The caller's process never
    imports provider code; real declarations come from a controlled child.
    """
    state = load_registry()
    record = state.providers.get(provider_id)
    if record is None:
        return None  # enable_provider reports the missing registration.
    if record.status not in USABLE_STATUSES:
        raise ProviderRegistryError(
            f"Provider {provider_id} 的当前风洞状态为 {record.status}，"
            "只有 PASS 或已接受轻微差异（ACCEPTED）可启用"
        )
    path = provider_dir(directory) / f"{provider_id}.py"
    if not path.is_file():
        raise ProviderRegistryError(
            f"Provider {provider_id} 的源文件不存在，无法确认当前指纹，已拒绝启用"
        )
    source_hash = source_hash_for(path)
    if record.source_hash != source_hash:
        raise ProviderRegistryError(
            f"Provider {provider_id} 的结论已过期（STALE）：Provider 源码已变化；"
            "请先重新 check/register"
        )
    capabilities = _capabilities_now(provider_id, directory, source_hash=source_hash)
    reason = currentness_reason(
        record,
        source_hash=source_hash,
        capabilities=capabilities,
    )
    if reason is not None:
        raise ProviderRegistryError(
            f"Provider {provider_id} 的结论已过期（STALE）：{reason}；请先重新 check/register"
        )
    return record.fingerprint


def _validate_interval(dataset: DatasetId, interval: str | None) -> None:
    expected = "1d" if dataset == "bars:1d" else ("30m" if dataset == "bars:30m" else None)
    if expected is None and interval not in (None, "-"):
        raise ValueError(f"{dataset} 不接受 interval，请使用 --interval -")
    if expected is not None and interval not in (expected, None):
        raise ValueError(f"{dataset} 的 interval 必须是 {expected}")


def list_providers(directory: str | Path | None = None) -> dict[str, Any]:
    """Discovery plus the persisted registry, with staleness recomputed live.

    This in-process variant is for tests and callers that already own a
    controlled worker. The CLI and web both use
    :func:`list_providers_isolated`, so production processes never import
    provider code just to render a listing.
    """
    return _listing(ProviderMetadataDiscovery.from_discovery(discover_providers(directory)))


_DISCOVERY_TTL_SECONDS = 5.0
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[
    str, tuple[float, tuple[tuple[str, int, int], ...], ProviderMetadataDiscovery]
] = {}


def clear_provider_discovery_cache() -> None:
    """Clear the short-lived child-process provider discovery cache."""
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.clear()


def _discovery_signature(root: Path) -> tuple[tuple[str, int, int], ...]:
    items: list[tuple[str, int, int]] = []
    for path in sorted(root.glob("*.py")):
        try:
            st = path.stat()
        except OSError:
            continue
        items.append((path.name, st.st_mtime_ns, st.st_size))
    return tuple(items)


def list_providers_isolated(directory: str | Path | None = None) -> dict[str, Any]:
    """Discover providers in a child process and return executable-free metadata.

    Discovery metadata is cached briefly keyed by ``(resolved_root, file_mtimes)``
    so rapid page reloads avoid respawning workers while edits invalidate
    immediately. Failures are never cached and ``_listing`` stays live.
    """
    from quantide.service.provider_runner import run_provider_discovery

    try:
        root = provider_dir(directory)
    except ValueError as exc:
        return _listing(
            ProviderMetadataDiscovery(
                str(directory or ""),
                skipped=checkout_rejection(directory, exc),
            )
        )
    if not root.is_dir() or not any(root.glob("*.py")):
        # Nothing can execute; avoid paying for a child process for an empty dir.
        return _listing(ProviderMetadataDiscovery(str(root)))

    cache_key = str(root.resolve())
    signature = _discovery_signature(root)
    now = time.monotonic()
    with _DISCOVERY_LOCK:
        cached = _DISCOVERY_CACHE.get(cache_key)
        if (
            cached is not None
            and cached[1] == signature
            and (now - cached[0]) <= _DISCOVERY_TTL_SECONDS
        ):
            return _listing(cached[2])

    outcome = run_provider_discovery(root)
    if not outcome.ok:
        return _listing(
            ProviderMetadataDiscovery(
                str(root),
                skipped=(
                    SkippedProviderEntry(
                        str(root),
                        SkippedProviderReason.DISCOVERY_FAILED,
                        f"{outcome.status}: {outcome.error or '受控子进程未返回结果'}",
                    ),
                ),
            )
        )
    discovery = ProviderMetadataDiscovery.from_payload(dict(outcome.value or {}))
    has_failure = any(
        entry.reason == SkippedProviderReason.DISCOVERY_FAILED for entry in discovery.skipped
    )
    if not has_failure:
        with _DISCOVERY_LOCK:
            _DISCOVERY_CACHE[cache_key] = (time.monotonic(), signature, discovery)
    return _listing(discovery)


def _listing(discovery: ProviderMetadataDiscovery) -> dict[str, Any]:
    """Join discovery metadata with the registry without touching user code."""
    state = load_registry()
    sample_version, sample_digest, checker_version, sample_problem = sample_gate()
    manifest_version = sample_version
    if not manifest_version:
        # Only for display when verification failed; the verdict stays STALE.
        try:
            manifest_version = load_manifest().sample_version
        except Exception:
            manifest_version = ""
    providers = []
    for provider in discovery.providers:
        record = state.providers.get(provider.provider_id)
        entry: dict[str, Any] = {
            "provider_id": provider.provider_id,
            "display_name": provider.display_name,
            "version": provider.version,
            "source_hash": provider.source_hash,
            "path": provider.path,
            "capabilities": [
                {
                    "dataset": capability.dataset,
                    "markets": list(capability.markets),
                    "interval": capability.interval,
                }
                for capability in provider.capabilities
            ],
            "status": Status.UNVERIFIED.value,
        }
        if record is not None:
            reason = sample_problem
            if reason is None:
                reason = stale_reason(
                    record,
                    source_hash=provider.source_hash,
                    sample_version=sample_version,
                    sample_digest=sample_digest,
                    checker_version=checker_version,
                    capabilities=provider.capabilities,
                )
            entry["status"] = Status.STALE.value if reason is not None else record.status
            if reason is not None:
                entry["stale_reason"] = reason
            entry["checked_at"] = record.checked_at
            entry["enabled_keys"] = sorted(
                key for key, owner in state.enabled.items() if owner == provider.provider_id
            )
        providers.append(entry)
    return {
        "directory": discovery.directory,
        "sample_version": manifest_version,
        "providers": providers,
        "skipped": [
            {"path": item.path, "reason": item.reason.value, "detail": item.detail}
            for item in discovery.skipped
        ],
        "enabled": dict(sorted(state.enabled.items())),
    }


def describe_capability(capability: DatasetCapability) -> dict[str, Any]:
    return {
        **capability_dict(capability),
        "exchanges": [exchange_for_market(market) for market in capability.markets],
    }


def error_code_for(exc: BaseException) -> str:
    return classify(exc).value


def market_of(market: str) -> str:
    return normalize_market(market)
