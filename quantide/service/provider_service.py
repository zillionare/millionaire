"""Shared provider service: check, register, enable and report.

The CLI and the web data-source page call these functions so both surfaces
write the same registry and apply the same gate. Provider code never runs in
the web process.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from quantide.data.datasets.discovery import (
    LoadedProvider,
    ProviderDiscovery,
    discover_providers,
)
from quantide.data.datasets.errors import ProviderError, classify
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    enable_provider,
    load_registry,
    record_check,
    stale_record,
)
from quantide.data.datasets.samples import SampleManifest, load_manifest, read_sample
from quantide.data.datasets.schema import DatasetId, exchange_for_market, normalize_market
from quantide.data.datasets.wind_tunnel import (
    CHECKER_VERSION,
    CoverageReport,
    ProviderWindTunnelReport,
    Status,
    WindTunnelCheck,
    compose_verdict,
    evaluate_provider,
    provider_fingerprint,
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


def _requests_for(capability: DatasetCapability) -> list[DatasetRequest]:
    """One request per declared market so market filters are exercised."""
    return [
        DatasetRequest(
            dataset=capability.dataset,
            markets=(market,),
            start=capability.start,
            end=capability.end,
            interval=capability.interval,
        )
        for market in sorted(capability.normalized_markets())
    ]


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


def _run_checks(
    provider: LoadedProvider, manifest: SampleManifest
) -> tuple[list[WindTunnelCheck], CoverageReport, Any]:
    ports = provider.ports()
    frames = _sample_frames()
    checks: list[WindTunnelCheck] = []
    coverages: list[CoverageReport] = []
    first = None
    for capability in provider.capabilities:
        for request in _requests_for(capability):
            capability_checks, coverage, difference = evaluate_provider(
                provider_id=provider.provider_id,
                capability=capability,
                request=request,
                read=ports.read,
                samples=manifest,
                sample_frames=frames,
            )
            checks.extend(capability_checks)
            coverages.append(coverage)
            if difference is not None and first is None:
                first = difference
    return checks, _merge_coverage(coverages), first


def _run_id(provider_id: str, fingerprint: str, now: dt.datetime) -> str:
    import hashlib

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
    isolated: bool = False,
) -> CheckOutcome:
    """Run L1/L2/L3 and build a fingerprinted report; does not persist.

    ``isolated=True`` runs the provider import and the reads in a child process
    (the default for the web and workbench paths); the CLI keeps the in-process
    path so its output stays streamable and testable.
    """
    discovery = discover_providers(directory)
    provider = _resolve(provider_id_or_path, discovery)
    manifest = load_manifest()
    if isolated:
        from quantide.service.provider_runner import run_provider_check

        outcome = run_provider_check(
            provider.provider_id, directory=directory or provider.path.parent
        )
        if not outcome.ok:
            raise ProviderError(
                f"Provider 风洞未能在受控子进程完成：{outcome.error or outcome.status}"
            )
        return _outcome_from_report(dict(outcome.value or {}))
    checks = _static_scan_checks(provider)
    if checks:
        return _report_outcome(provider, manifest, checks, CoverageReport(), None, now)
    checks, coverage, first = _run_checks(provider, manifest)
    return _report_outcome(provider, manifest, checks, coverage, first, now)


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
    )
    return CheckOutcome(report=report, exit_code=STATUS_EXIT[verdict])


def _outcome_from_report(payload: dict[str, Any]) -> CheckOutcome:
    """Rebuild a CheckOutcome from the plain dict the child returned."""
    from quantide.data.datasets.wind_tunnel import ProviderWindTunnelReport

    status = Status(str(payload["status"]))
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
        first_difference=None,
        generated_at=str(payload.get("generated_at") or ""),
    )
    return CheckOutcome(report=report, exit_code=STATUS_EXIT[status])


def register_provider(
    provider_id: str,
    *,
    directory: str | Path | None = None,
    now: dt.datetime | None = None,
) -> CheckOutcome:
    """Re-check and persist only when the current fingerprint is PASS."""
    outcome = check_provider(provider_id, directory=directory, now=now)
    discovery = discover_providers(directory)
    provider = _resolve(provider_id, discovery)
    manifest = load_manifest()
    if outcome.status is not Status.PASS:
        return outcome
    record_check(
        provider_id=provider.provider_id,
        version=provider.version,
        source_hash=provider.source_hash,
        sample_version=manifest.sample_version,
        checker_version=CHECKER_VERSION,
        fingerprint=outcome.report.fingerprint,
        status=outcome.status.value,
        capabilities=provider.capabilities,
        now=now,
    )
    return outcome


def enable(provider_id: str, *, dataset: DatasetId, market: str, interval: str | None) -> str:
    """Enable a registered provider for one atomic key."""
    _validate_interval(dataset, interval)
    return enable_provider(provider_id, dataset=dataset, market=market, interval=interval)


def _validate_interval(dataset: DatasetId, interval: str | None) -> None:
    expected = "1d" if dataset == "bars:1d" else ("30m" if dataset == "bars:30m" else None)
    if expected is None and interval not in (None, "-"):
        raise ValueError(f"{dataset} 不接受 interval，请使用 --interval -")
    if expected is not None and interval not in (expected, None):
        raise ValueError(f"{dataset} 的 interval 必须是 {expected}")


def list_providers(directory: str | Path | None = None) -> dict[str, Any]:
    """Discovery plus the persisted registry, with staleness recomputed live."""
    discovery = discover_providers(directory)
    state = load_registry()
    manifest = load_manifest()
    providers = []
    for provider in discovery.providers:
        record = state.providers.get(provider.provider_id)
        entry: dict[str, Any] = {
            "provider_id": provider.provider_id,
            "display_name": provider.display_name,
            "version": provider.version,
            "source_hash": provider.source_hash,
            "path": str(provider.path),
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
            entry["status"] = (
                Status.STALE.value
                if stale_record(
                    record,
                    source_hash=provider.source_hash,
                    sample_version=manifest.sample_version,
                )
                else record.status
            )
            entry["checked_at"] = record.checked_at
            entry["enabled_keys"] = sorted(
                key for key, owner in state.enabled.items() if owner == provider.provider_id
            )
        providers.append(entry)
    return {
        "directory": discovery.directory,
        "sample_version": manifest.sample_version,
        "providers": providers,
        "skipped": [
            {"path": item.path, "reason": item.reason.value, "detail": item.detail}
            for item in discovery.skipped
        ],
        "enabled": dict(sorted(state.enabled.items())),
    }


def describe_capability(capability: DatasetCapability) -> dict[str, Any]:
    return {
        "dataset": capability.dataset,
        "markets": list(capability.markets),
        "interval": capability.interval,
        "start": capability.start,
        "end": capability.end,
        "exchanges": [exchange_for_market(market) for market in capability.markets],
    }


def error_code_for(exc: BaseException) -> str:
    return classify(exc).value


def market_of(market: str) -> str:
    return normalize_market(market)
