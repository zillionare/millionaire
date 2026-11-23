"""Provider sync: gated, scoped writes into the local standard storage.

Only a registered provider whose current fingerprint is PASS may write, and
only into keys the enable table assigns to it. A request that names a key owned
by another provider is refused per key rather than silently overwritten.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import polars as pl

from quantide.data.datasets.discovery import LoadedProvider, discover_providers
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    RegistryState,
    enable_key,
    load_registry,
    stale_record,
)
from quantide.data.datasets.samples import load_manifest
from quantide.data.datasets.schema import DatasetId, normalize_market, schema_for
from quantide.data.datasets.store import AUX_DATASETS, SyncResult, write_aux
from quantide.data.datasets.validation import validate_frame


class SyncRefused(RuntimeError):
    """The provider may not sync (unregistered, stale, or key not enabled)."""


@dataclass(frozen=True)
class SyncPlan:
    """The (dataset, market) slices a sync will attempt and those it refuses."""

    allowed: tuple[tuple[DatasetId, str], ...] = ()
    refused: tuple[dict[str, str], ...] = ()
    results: tuple[SyncResult, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": [f"{dataset}|{market}" for dataset, market in self.allowed],
            "refused": list(self.refused),
            "results": [result.as_dict() for result in self.results],
            "rows_written": sum(result.rows_written for result in self.results),
        }


def _registered(provider: LoadedProvider) -> None:
    state = load_registry()
    record = state.providers.get(provider.provider_id)
    if record is None:
        raise SyncRefused(
            f"Provider {provider.provider_id} 尚未注册，请先 provider check 并 register"
        )
    manifest = load_manifest()
    if stale_record(
        record, source_hash=provider.source_hash, sample_version=manifest.sample_version
    ):
        raise SyncRefused(
            f"Provider {provider.provider_id} 的指纹已变化（STALE），请重新 check 与 register"
        )
    if record.status != "PASS":
        raise SyncRefused(
            f"Provider {provider.provider_id} 的当前状态为 {record.status}，只有 PASS 可同步"
        )


def _selected(
    provider: LoadedProvider,
    datasets: list[str] | None,
    markets: list[str] | None,
) -> list[tuple[DatasetCapability, str]]:
    wanted_datasets = {str(item) for item in datasets or []}
    wanted_markets = {normalize_market(item) for item in markets or []}
    selected: list[tuple[DatasetCapability, str]] = []
    for capability in provider.capabilities:
        if wanted_datasets and capability.dataset not in wanted_datasets:
            continue
        for market in sorted(capability.normalized_markets()):
            if wanted_markets and market not in wanted_markets:
                continue
            selected.append((capability, market))
    return selected


def _ownership(
    state: RegistryState,
    provider_id: str,
    dataset: DatasetId,
    market: str,
    interval: str | None,
) -> tuple[bool, str]:
    key = enable_key(dataset, market, interval)
    owner = state.enabled.get(key)
    if owner == provider_id:
        return True, key
    if owner is None:
        return False, key
    return False, key


def plan_sync(
    provider: LoadedProvider,
    *,
    datasets: list[str] | None = None,
    markets: list[str] | None = None,
) -> SyncPlan:
    """Split the requested slices into owned and refused ones."""
    state = load_registry()
    allowed: list[tuple[DatasetId, str]] = []
    refused: list[dict[str, str]] = []
    for capability, market in _selected(provider, datasets, markets):
        owned, key = _ownership(
            state, provider.provider_id, capability.dataset, market, capability.interval
        )
        if owned:
            allowed.append((capability.dataset, market))
        else:
            refused.append(
                {
                    "code": "not_enabled",
                    "key": key,
                    "message": (
                        f"{key} 未由 {provider.provider_id} 启用；不会覆盖其它 Provider 的数据"
                    ),
                }
            )
    return SyncPlan(allowed=tuple(allowed), refused=tuple(refused))


def _date_bounds(start: str | None, end: str | None) -> tuple[dt.date | None, dt.date | None]:
    return (
        dt.date.fromisoformat(start) if start else None,
        dt.date.fromisoformat(end) if end else None,
    )


def _write_dataset(
    provider: LoadedProvider,
    capability: DatasetCapability,
    market: str,
    start: dt.date | None,
    end: dt.date | None,
    home: str | Path | None,
) -> SyncResult:
    request = DatasetRequest(
        dataset=capability.dataset,
        markets=(market,),
        start=start.isoformat() if start else None,
        end=end.isoformat() if end else None,
        interval=capability.interval,
    )
    frame = provider.ports().read(request)
    if frame is None or frame.is_empty():
        return SyncResult(capability.dataset, 0, 0, 0, ("empty_response",))
    violations = validate_frame(capability.dataset, frame)
    if violations:
        first = violations[0]
        raise SyncRefused(f"{capability.dataset} 不符合标准契约：{first.field} {first.message}")
    frame = _restrict(frame, capability.dataset, start, end)
    if capability.dataset in AUX_DATASETS:
        written = write_aux(capability.dataset, frame, home)
        return SyncResult(capability.dataset, written, 0, written)
    # bars/calendar/security_list are written by the existing standard sync path;
    # here we only report what a provider supplied so the caller can hand it on.
    return SyncResult(capability.dataset, frame.height, 0, 0)


def _restrict(
    frame: pl.DataFrame, dataset: DatasetId, start: dt.date | None, end: dt.date | None
) -> pl.DataFrame:
    schema = schema_for(dataset)
    date_column = "date" if "date" in schema.columns else "valid_from"
    if date_column not in frame.columns:
        return frame
    if start is not None:
        frame = frame.filter(pl.col(date_column).cast(pl.Date) >= start)
    if end is not None:
        frame = frame.filter(pl.col(date_column).cast(pl.Date) <= end)
    return frame


def sync_provider(
    provider_id: str,
    *,
    start: str | None = None,
    end: str | None = None,
    datasets: list[str] | None = None,
    markets: list[str] | None = None,
    directory: str | Path | None = None,
    home: str | Path | None = None,
) -> SyncPlan:
    """Run a gated, scoped sync and report per-dataset write counts."""
    provider = discover_providers(directory).get(provider_id)
    if provider is None:
        raise ProviderRegistryError(f"找不到 Provider：{provider_id}")
    _registered(provider)
    plan = plan_sync(provider, datasets=datasets, markets=markets)
    results = _run_writes(provider, plan, _date_bounds(start, end), home)
    return SyncPlan(allowed=plan.allowed, refused=plan.refused, results=tuple(results))


def _run_writes(
    provider: LoadedProvider,
    plan: SyncPlan,
    bounds: tuple[dt.date | None, dt.date | None],
    home: str | Path | None,
) -> list[SyncResult]:
    results: list[SyncResult] = []
    for capability in provider.capabilities:
        owned = [market for dataset, market in plan.allowed if dataset == capability.dataset]
        for market in owned:
            results.append(_write_dataset(provider, capability, market, bounds[0], bounds[1], home))
    return results
