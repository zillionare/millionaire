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
from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    release_provider_memory,
)
from quantide.data.datasets.registry import (
    USABLE_STATUSES,
    ProviderRegistryError,
    RegistryState,
    currentness_reason,
    enable_key,
    load_registry,
)
from quantide.data.datasets.schema import DatasetId, normalize_market, schema_for
from quantide.data.datasets.store import (
    SyncResult,
    merge_daily_parts,
    write_aux,
    write_calendar,
    write_daily_bars,
    write_minute_bars,
    write_security_list,
)
from quantide.data.datasets.validation import validate_frame


class SyncRefused(RuntimeError):
    """The provider may not sync (unregistered, stale, or key not enabled)."""


@dataclass(frozen=True)
class SyncPlan:
    """The (dataset, market) slices a sync will attempt and those it refuses."""

    allowed: tuple[tuple[DatasetId, str], ...] = ()
    refused: tuple[dict[str, str], ...] = ()
    results: tuple[SyncResult, ...] = field(default_factory=tuple)
    written_slices: tuple[dict[str, Any], ...] = ()
    failed_slices: tuple[dict[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": [f"{dataset}|{market}" for dataset, market in self.allowed],
            "refused": list(self.refused),
            "results": [result.as_dict() for result in self.results],
            "rows_written": sum(result.rows_written for result in self.results),
            "written_slices": list(self.written_slices),
            "failed_slices": list(self.failed_slices),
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


# Keep the peak of the four-way daily join well below the isolated 512 MiB
# budget.  The window is inclusive and is deliberately a calendar window so a
# provider can still use its normal full-market-by-day request strategy.
DAILY_SYNC_CHUNK_DAYS = 31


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
    if record.status not in USABLE_STATUSES:
        raise SyncRefused(
            f"Provider {provider.provider_id} 的当前状态为 {record.status}，"
            "只有 PASS 或已接受轻微差异（ACCEPTED）可同步"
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


def _st_verified(provider_id: str) -> bool:
    """Only a provider whose standalone st_status matched the sample may store ST."""
    record = load_registry().providers.get(provider_id)
    return bool(record is not None and record.st_verified)


def _without_st(frame: pl.DataFrame) -> pl.DataFrame:
    """Never persist unverified ST: keep the column but write NULL."""
    if "is_st" not in frame.columns:
        return frame
    return frame.with_columns(pl.lit(None, dtype=pl.Boolean).alias("is_st"))


def _read_for(
    provider: LoadedProvider,
    dataset: DatasetId,
    capability: DatasetCapability,
    market: str,
    start: dt.date | None,
    end: dt.date | None,
    assets: tuple[str, ...] = (),
) -> pl.DataFrame:
    request = DatasetRequest(
        dataset=dataset,
        markets=(market,),
        assets=assets,
        start=start.isoformat() if start else None,
        end=end.isoformat() if end else None,
        interval=capability.interval,
    )
    frame = provider.ports().read(request)
    return frame if frame is not None else schema_for(dataset).empty()


def _scoped_frame(
    frame: pl.DataFrame,
    dataset: DatasetId,
    market: str,
    assets: tuple[str, ...],
    start: dt.date | None,
    end: dt.date | None,
) -> tuple[pl.DataFrame, tuple[str, ...]]:
    frame, refused_market = _restrict_market(frame, market)
    frame, refused_assets = _restrict_assets(frame, assets)
    frame = _restrict(frame, dataset, start, end)
    return frame, (*refused_market, *refused_assets)


def _require_contract(dataset: DatasetId, frame: pl.DataFrame) -> None:
    violations = validate_frame(dataset, frame)
    if violations:
        first = violations[0]
        raise SyncRefused(f"{dataset} 不符合标准契约：{first.field} {first.message}")


def _read_scoped(
    provider: LoadedProvider,
    dataset: DatasetId,
    market: str,
    start: dt.date | None,
    end: dt.date | None,
    assets: tuple[str, ...],
    *,
    request_assets: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Read one dataset slice with the dataset's own capability, then scope it."""
    capability = _capability_for(provider, dataset)
    if capability is None:
        return schema_for(dataset).empty()
    frame = _read_for(
        provider,
        dataset,
        capability,
        market,
        start,
        end,
        assets if request_assets is None else request_assets,
    )
    if frame.is_empty():
        return frame
    scoped, _ = _scoped_frame(frame, dataset, market, assets, start, end)
    return scoped


def _compose_daily(
    provider: LoadedProvider,
    capability: DatasetCapability,
    market: str,
    start: dt.date | None,
    end: dt.date | None,
    home: str | Path | None,
    assets: tuple[str, ...],
) -> SyncResult:
    """Join pure bars:1d with adjust/limit(/ST) in memory before one write."""
    bars = _read_for(provider, "bars:1d", capability, market, start, end, assets)
    if bars.is_empty():
        return SyncResult("bars:1d", 0, 0, 0, ("empty_response",))
    bars, refused = _scoped_frame(bars, "bars:1d", market, assets, start, end)
    if bars.is_empty():
        return SyncResult("bars:1d", 0, 0, 0, (*refused, "empty_after_scope"))
    _require_contract("bars:1d", bars)
    scope_assets = tuple(sorted({str(item) for item in bars["asset"].unique().to_list()}))
    # An empty asset list is the contract's full-market request.  Requesting
    # each auxiliary dataset by date lets providers use one efficient market
    # call, while the framework still scopes the response to the bar assets.
    adjust = _read_scoped(
        provider,
        "adj_factor",
        market,
        start,
        end,
        scope_assets,
        request_assets=(),
    )
    limits = _read_scoped(
        provider,
        "limit_price",
        market,
        start,
        end,
        scope_assets,
        request_assets=(),
    )
    _require_contract("adj_factor", adjust)
    _require_contract("limit_price", limits)
    st = _optional_st(provider, market, start, end, scope_assets)
    merged = merge_daily_parts(bars, adjust, limits, st)
    written = write_daily_bars(merged, home)
    return SyncResult("bars:1d", written, written, 0, refused, rows_received=merged.height)


def _capability_for(provider: LoadedProvider, dataset: DatasetId) -> DatasetCapability | None:
    return next((item for item in provider.capabilities if item.dataset == dataset), None)


def _optional_st(
    provider: LoadedProvider,
    market: str,
    start: dt.date | None,
    end: dt.date | None,
    assets: tuple[str, ...],
) -> pl.DataFrame | None:
    """Return independent st_status rows only when available and ST-verified."""
    capability = _capability_for(provider, "st_status")
    if capability is None or provider.unavailable_reason("st_status") is not None:
        return None
    if not _st_verified(provider.provider_id):
        return None
    frame = _read_for(provider, "st_status", capability, market, start, end, ())
    if frame.is_empty():
        return None
    scoped, _ = _scoped_frame(frame, "st_status", market, assets, start, end)
    _require_contract("st_status", scoped)
    return scoped


def _write_dataset(
    provider: LoadedProvider,
    capability: DatasetCapability,
    market: str,
    start: dt.date | None,
    end: dt.date | None,
    home: str | Path | None,
    assets: tuple[str, ...] = (),
) -> SyncResult:
    if capability.dataset == "bars:1d":
        return _compose_daily(provider, capability, market, start, end, home, assets)
    if capability.dataset == "bars:30m" and provider.unavailable_reason("bars:30m") is not None:
        return SyncResult("bars:30m", 0, 0, 0, ("unavailable_skipped",))
    frame = _read_for(provider, capability.dataset, capability, market, start, end, assets)
    if frame.is_empty():
        return SyncResult(capability.dataset, 0, 0, 0, ("empty_response",))
    frame, refused = _scoped_frame(frame, capability.dataset, market, assets, start, end)
    if frame.is_empty():
        return SyncResult(capability.dataset, 0, 0, 0, (*refused, "empty_after_scope"))
    _require_contract(capability.dataset, frame)
    if capability.dataset == "st_status" and not _st_verified(provider.provider_id):
        return SyncResult(
            "st_status", 0, 0, 0, (*refused, "st_unverified"), rows_received=frame.height
        )
    if capability.dataset in {"st_status", "limit_price", "adj_factor", "security_history"}:
        written = write_aux(capability.dataset, frame, home)
        return SyncResult(
            capability.dataset, written, 0, written, refused, rows_received=frame.height
        )
    if capability.dataset == "bars:30m":
        written = write_minute_bars(frame, home)
        return SyncResult("bars:30m", written, 0, 0, refused, rows_received=frame.height)
    if capability.dataset == "calendar":
        written = write_calendar(frame, home)
        return SyncResult("calendar", written, 0, 0, refused, rows_received=frame.height)
    if capability.dataset == "security_list":
        written = write_security_list(frame, home)
        return SyncResult("security_list", written, 0, 0, refused, rows_received=frame.height)
    return SyncResult(
        capability.dataset,
        0,
        0,
        0,
        (*refused, "not_writable"),
        rows_received=frame.height,
    )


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


def _restrict_assets(
    frame: pl.DataFrame, assets: tuple[str, ...]
) -> tuple[pl.DataFrame, tuple[str, ...]]:
    """Enforce the caller's asset scope before anything is written.

    A provider may ignore ``DatasetRequest.assets`` (it is a scope hint, not a
    trusted guarantee), so the framework must filter the returned frame itself.
    Otherwise a one-asset sample sync can silently write the whole market.
    """
    wanted = {str(asset).strip().upper() for asset in assets if str(asset).strip()}
    if not wanted or "asset" not in frame.columns:
        return frame, ()
    normalized = frame["asset"].cast(pl.Utf8).str.to_uppercase()
    keep = normalized.is_in(wanted)
    if keep.all():
        return frame, ()
    kept = frame.filter(keep)
    refused = frame.filter(~keep)
    names = sorted({str(asset) for asset in refused["asset"].to_list()})
    preview = ",".join(names[:5])
    return kept, (f"refused_assets:{refused.height}:{preview}",)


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
    assets: list[str] | tuple[str, ...] | None = None,
    directory: str | Path | None = None,
    home: str | Path | None = None,
) -> SyncPlan:
    """Run a gated, scoped sync and report per-dataset write counts.

    ``assets`` optionally narrows reads to the listed securities; omitting it
    keeps the full-market semantics (``assets=()`` on the provider request).
    """
    provider = discover_providers(directory).get(provider_id)
    if provider is None:
        raise ProviderRegistryError(f"找不到 Provider：{provider_id}")
    _registered(provider)
    plan = plan_sync(provider, datasets=datasets, markets=markets)
    results, written_slices, failed_slices = _run_writes(
        provider, plan, _date_bounds(start, end), home, tuple(assets or ())
    )
    return SyncPlan(
        allowed=plan.allowed,
        refused=plan.refused,
        results=tuple(results),
        written_slices=tuple(written_slices),
        failed_slices=tuple(failed_slices),
    )


def _outcome_from_plan(plan: SyncPlan) -> SyncOutcome:
    if plan.failed_slices:
        if plan.written_slices:
            return SyncOutcome(
                status="partial",
                plan=plan,
                error=(
                    f"部分切片失败（已写 {len(plan.written_slices)} 个，"
                    f"失败 {len(plan.failed_slices)} 个）"
                ),
            )
        return SyncOutcome(
            status="failed",
            plan=plan,
            error=f"{len(plan.failed_slices)} 个切片同步失败",
        )
    if plan.results and all("not_writable" in item.skipped for item in plan.results):
        return SyncOutcome(
            status="not_writable",
            plan=plan,
            error="目标数据集不支持写入本地存储，仅用于验证与转发（not_writable）",
        )
    return SyncOutcome(status="succeeded", plan=plan)


def sync_provider_isolated(
    provider_id: str,
    *,
    start: str | None = None,
    end: str | None = None,
    datasets: list[str] | None = None,
    markets: list[str] | None = None,
    assets: list[str] | tuple[str, ...] | None = None,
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
        assets=list(assets or []) or None,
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
    plan = _plan_from_payload(dict(payload.get("plan") or {}))
    return _outcome_from_plan(plan)


def _parse_allowed_slices(raw_allowed: Any) -> tuple[tuple[DatasetId, str], ...]:
    allowed: list[tuple[DatasetId, str]] = []
    for item in raw_allowed or []:
        dataset, _, market = str(item).partition("|")
        if dataset and market:
            allowed.append((cast(DatasetId, dataset), market))
    return tuple(allowed)


def _parse_refused_slices(raw_refused: Any) -> tuple[dict[str, str], ...]:
    return tuple(
        {
            "code": str(item.get("code") or ""),
            "key": str(item.get("key") or ""),
            "message": str(item.get("message") or ""),
        }
        for item in raw_refused or []
        if isinstance(item, dict)
    )


def _parse_sync_results(raw_results: Any) -> tuple[SyncResult, ...]:
    return tuple(
        SyncResult(
            dataset=cast(DatasetId, str(item.get("dataset") or "")),
            rows_written=int(item.get("rows_written") or 0),
            rows_merged_into_daily=int(item.get("rows_merged_into_daily") or 0),
            rows_written_to_aux=int(item.get("rows_written_to_aux") or 0),
            skipped=tuple(str(value) for value in item.get("skipped") or []),
            rows_received=int(item.get("rows_received") or 0),
        )
        for item in raw_results or []
        if isinstance(item, dict)
    )


def _dict_tuple(raw: Any) -> tuple[dict[str, Any], ...]:
    return tuple(dict(item) for item in raw or [] if isinstance(item, dict))


def _plan_from_payload(payload: dict[str, Any]) -> SyncPlan:
    """Rebuild the child's plain plan without trusting unknown shapes."""
    return SyncPlan(
        allowed=_parse_allowed_slices(payload.get("allowed")),
        refused=_parse_refused_slices(payload.get("refused")),
        results=_parse_sync_results(payload.get("results")),
        written_slices=_dict_tuple(payload.get("written_slices")),
        failed_slices=_dict_tuple(payload.get("failed_slices")),
    )


def _execute_slice(
    provider: LoadedProvider,
    capability: DatasetCapability,
    market: str,
    bounds: tuple[dt.date | None, dt.date | None],
    home: str | Path | None,
    has_prior_progress: bool,
    assets: tuple[str, ...] = (),
) -> tuple[SyncResult | None, dict[str, Any] | None]:
    key = enable_key(capability.dataset, market, capability.interval)
    try:
        result = _write_dataset(provider, capability, market, bounds[0], bounds[1], home, assets)
        return result, None
    except SyncRefused:
        if not has_prior_progress:
            raise
        return None, {
            "key": key,
            "dataset": capability.dataset,
            "market": market,
            "error": "SyncRefused",
        }
    except Exception as exc:
        return None, {
            "key": key,
            "dataset": capability.dataset,
            "market": market,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _daily_chunks(
    bounds: tuple[dt.date | None, dt.date | None],
) -> tuple[tuple[dt.date | None, dt.date | None], ...]:
    """Split a bounded daily request into small inclusive calendar windows."""
    start, end = bounds
    if start is None or end is None or end <= start:
        return (bounds,)
    chunks: list[tuple[dt.date, dt.date]] = []
    cursor = start
    step = dt.timedelta(days=DAILY_SYNC_CHUNK_DAYS - 1)
    while cursor <= end:
        chunk_end = min(cursor + step, end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + dt.timedelta(days=1)
    return tuple(chunks)


def _merge_sync_result(previous: SyncResult | None, current: SyncResult) -> SyncResult:
    """Aggregate date chunks while retaining one result per dataset/market."""
    if previous is None:
        return current
    return SyncResult(
        dataset=current.dataset,
        rows_written=previous.rows_written + current.rows_written,
        rows_merged_into_daily=(previous.rows_merged_into_daily + current.rows_merged_into_daily),
        rows_written_to_aux=previous.rows_written_to_aux + current.rows_written_to_aux,
        skipped=tuple(dict.fromkeys((*previous.skipped, *current.skipped))),
        rows_received=previous.rows_received + current.rows_received,
    )


def _run_writes(
    provider: LoadedProvider,
    plan: SyncPlan,
    bounds: tuple[dt.date | None, dt.date | None],
    home: str | Path | None,
    assets: tuple[str, ...] = (),
) -> tuple[list[SyncResult], list[dict[str, Any]], list[dict[str, Any]]]:
    result_by_slice: dict[tuple[DatasetId, str], SyncResult] = {}
    written_slices: list[dict[str, Any]] = []
    failed_slices: list[dict[str, Any]] = []
    for capability in provider.capabilities:
        owned = [market for dataset, market in plan.allowed if dataset == capability.dataset]
        for market in owned:
            _run_market_writes(
                _MarketWriteContext(
                    provider=provider,
                    capability=capability,
                    market=market,
                    bounds=bounds,
                    home=home,
                    assets=assets,
                    result_by_slice=result_by_slice,
                    written_slices=written_slices,
                    failed_slices=failed_slices,
                )
            )
    return list(result_by_slice.values()), written_slices, failed_slices


@dataclass
class _MarketWriteContext:
    provider: LoadedProvider
    capability: Any
    market: str
    bounds: tuple[dt.date | None, dt.date | None]
    home: str | Path | None
    assets: tuple[str, ...]
    result_by_slice: dict[tuple[DatasetId, str], SyncResult]
    written_slices: list[dict[str, Any]]
    failed_slices: list[dict[str, Any]]


def _run_market_writes(context: _MarketWriteContext) -> None:
    key = enable_key(context.capability.dataset, context.market, context.capability.interval)
    chunks = (
        _daily_chunks(context.bounds)
        if context.capability.dataset == "bars:1d"
        else (context.bounds,)
    )
    for chunk in chunks:
        prior = bool(context.written_slices or context.failed_slices or context.result_by_slice)
        result, failed = _execute_slice(
            context.provider,
            context.capability,
            context.market,
            chunk,
            context.home,
            prior,
            context.assets,
        )
        if failed is not None:
            context.failed_slices.append(failed)
            _release_daily_provider(context.provider, context.capability)
            continue
        assert result is not None
        slice_key = (context.capability.dataset, context.market)
        context.result_by_slice[slice_key] = _merge_sync_result(
            context.result_by_slice.get(slice_key), result
        )
        if result.rows_written > 0:
            _record_written_slice(
                context.written_slices,
                key,
                context.capability,
                context.market,
                result.rows_written,
            )
        _release_daily_provider(context.provider, context.capability)


def _release_daily_provider(provider: LoadedProvider, capability: Any) -> None:
    if capability.dataset == "bars:1d":
        release_provider_memory(provider.provider)


def _record_written_slice(
    written_slices: list[dict[str, Any]],
    key: str,
    capability: Any,
    market: str,
    rows_written: int,
) -> None:
    existing = next((item for item in written_slices if item["key"] == key), None)
    if existing is not None:
        existing["rows_written"] += rows_written
        return
    written_slices.append(
        {
            "key": key,
            "dataset": capability.dataset,
            "market": market,
            "rows_written": rows_written,
        }
    )
