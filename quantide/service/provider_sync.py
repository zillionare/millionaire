"""Provider sync: gated, scoped writes into the local standard storage.

Only a registered provider whose current fingerprint is PASS may write, and
only into keys the enable table assigns to it. A request that names a key owned
by another provider is refused per key rather than silently overwritten.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import polars as pl

from quantide.data.datasets.discovery import LoadedProvider, discover_providers
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    RegistryState,
    currentness_reason,
    enable_key,
    load_registry,
)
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


@dataclass(frozen=True)
class SyncOutcome:
    """What a controlled sync child produced, or why it could not finish.

    ``plan`` is populated only for a completed child; ``status`` keeps timeout,
    memory, cancelled and failed distinct so a caller never reports a false
    success.
    """

    status: str
    plan: SyncPlan | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "succeeded" and self.plan is not None


def _registered(provider: LoadedProvider) -> None:
    state = load_registry()
    record = state.providers.get(provider.provider_id)
    if record is None:
        raise SyncRefused(
            f"Provider {provider.provider_id} 尚未注册，请先 provider check 并 register"
        )
    reason = currentness_reason(
        record,
        source_hash=provider.source_hash,
        capabilities=provider.capabilities,
    )
    if reason is not None:
        raise SyncRefused(
            f"Provider {provider.provider_id} 的结论已过期（STALE）：{reason}；"
            "请重新 check 与 register"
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
    frame, refused = _restrict_market(frame, market)
    frame = _restrict(frame, capability.dataset, start, end)
    if capability.dataset in AUX_DATASETS:
        written = write_aux(capability.dataset, frame, home)
        return SyncResult(capability.dataset, written, 0, written, refused)
    # R-16: bars/calendar/security_list are not written by the provider sync path,
    # so report zero rows written (not the supplied height) and mark it clearly.
    return SyncResult(capability.dataset, 0, 0, 0, (*refused, "not_writable"))


def _restrict_market(frame: pl.DataFrame, market: str) -> tuple[pl.DataFrame, tuple[str, ...]]:
    """Drop rows whose asset belongs to another market (R-15).

    A provider enabled only for ``SH`` must not overwrite ``SZ`` rows another
    owner wrote: a row whose ``market_for_asset`` is not this market is refused
    and counted, not upserted.
    """
    from quantide.data.datasets.schema import market_for_asset

    if "asset" not in frame.columns or not market:
        return frame, ()

    def _belongs(asset: str) -> bool:
        try:
            return market_for_asset(asset) == market
        except ValueError:
            return False

    mask = [_belongs(str(asset)) for asset in frame["asset"].to_list()]
    if all(mask):
        return frame, ()
    kept = frame.filter(pl.Series(mask))
    refused = frame.filter(~pl.Series(mask))
    markets = sorted({str(asset).rsplit(".", 1)[-1] for asset in refused["asset"].to_list()})
    return kept, (f"refused_market_rows:{len(refused)}:{','.join(markets)}",)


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


def sync_provider_isolated(
    provider_id: str,
    *,
    start: str | None = None,
    end: str | None = None,
    datasets: list[str] | None = None,
    markets: list[str] | None = None,
    directory: str | Path | None = None,
    data_home: str | Path | None = None,
    timeout: float | None = None,
    cancel: Any = None,
) -> SyncOutcome:
    """Run the gated sync in a controlled child and rebuild its plain plan.

    The caller's process never imports the provider or reads its data. The
    child resolves the registration/current-fingerprint/enable-key gates and
    performs the writes; the parent only reconstructs the reported counts and
    refusals. A child that times out, exceeds memory, is cancelled or crashes
    is reported as such and never as a successful sync.
    """
    from quantide.config.paths import normalize_data_home
    from quantide.service.provider_runner import SYNC_TIMEOUT_SECONDS, run_provider_sync

    outcome = run_provider_sync(
        provider_id,
        directory=None if directory is None else Path(directory).expanduser().absolute(),
        data_home=normalize_data_home(data_home),
        start=start,
        end=end,
        datasets=datasets,
        markets=markets,
        timeout=SYNC_TIMEOUT_SECONDS if timeout is None else timeout,
        cancel=cancel,
    )
    if not outcome.ok:
        return SyncOutcome(status=outcome.status, error=outcome.error)
    return _interpret_sync_payload(dict(outcome.value or {}))


def _interpret_sync_payload(payload: dict[str, Any]) -> SyncOutcome:
    """Turn the child's plain payload into a plan or a classified outcome."""
    state = str(payload.get("status") or "")
    if state == "refused":
        raise SyncRefused(str(payload.get("message") or "同步被拒绝"))
    if state == "error":
        message = str(payload.get("message") or "同步子进程拒绝了请求")
        if str(payload.get("code") or "") == "invalid_request":
            raise ProviderRegistryError(message)
        return SyncOutcome(status="failed", error=message)
    if state != "plan":
        return SyncOutcome(status="failed", error=f"未知子进程结果：{state or 'empty'}")
    return SyncOutcome(status="succeeded", plan=_plan_from_payload(dict(payload.get("plan") or {})))


def _plan_from_payload(payload: dict[str, Any]) -> SyncPlan:
    """Rebuild the child's plain plan without trusting unknown shapes."""
    allowed: list[tuple[DatasetId, str]] = []
    for item in payload.get("allowed") or []:
        text = str(item)
        dataset, _, market = text.partition("|")
        if dataset and market:
            allowed.append((cast(DatasetId, dataset), market))
    refused = tuple(
        {
            "code": str(item.get("code") or ""),
            "key": str(item.get("key") or ""),
            "message": str(item.get("message") or ""),
        }
        for item in payload.get("refused") or []
        if isinstance(item, dict)
    )
    results = tuple(
        SyncResult(
            dataset=cast(DatasetId, str(item.get("dataset") or "")),
            rows_written=int(item.get("rows_written") or 0),
            rows_merged_into_daily=int(item.get("rows_merged_into_daily") or 0),
            rows_written_to_aux=int(item.get("rows_written_to_aux") or 0),
            skipped=tuple(str(value) for value in item.get("skipped") or []),
        )
        for item in payload.get("results") or []
        if isinstance(item, dict)
    )
    return SyncPlan(allowed=tuple(allowed), refused=refused, results=results)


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
