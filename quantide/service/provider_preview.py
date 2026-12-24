"""Isolated bounded preview for provider coverage and factor rebase planning.

Runs in a child process so user/AI provider code is never imported by the web
or sync parent.  Only plain JSON findings cross the process boundary.

Coverage pre-check and factor pre-check are decoupled:

* coverage reads a bounded sample for all five required datasets and for
  optional datasets that are available, and only checks declarations/reasons
  for optional datasets declared unavailable (never the local full asset list);
* the factor pre-check only calls ``read_adj_factor`` for each in-market
  asset's last local adjust day, never ``read_bars_1d``/``read_limit_price``/
  ``read_st_status`` or the whole historical window.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from quantide.data.datasets.ports import release_provider_memory
from quantide.service.process_runner import isolated_cwd, run_isolated
from quantide.service.provider_runner import (
    DEFAULT_MEMORY_BYTES,
    IsolatedOutcome,
    _bind_data_home,
    _finish,
    _mount_provider_private_site,
    _payload,
    _prepare_child,
)

PREVIEW_TIMEOUT_SECONDS = 150.0
FACTOR_REQUEST_ASSET_LIMIT = 500


@dataclass
class _PreviewState:
    """Accumulate bounded coverage preview frames while capabilities are read."""

    ports: Any
    frames: dict[str, list[Any]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)

    def collect(self, dataset: str, capability: Any) -> None:
        from quantide.data.datasets.samples import read_sample
        from quantide.data.datasets.scope import read_sample_window

        request = _coverage_request(dataset, capability)
        self.requests.append(_request_summary(request, capability))
        try:
            sample = read_sample("st_status") if dataset == "st_status" else None
            frame = read_sample_window(self.ports.read, request, sample)
        except Exception as exc:  # provider read failure becomes a finding
            self.errors[dataset] = f"{type(exc).__name__}: {exc}"
            return
        if frame is None:
            return
        markets = tuple(sorted(capability.normalized_markets()))
        frame = _filter_preview_markets(frame, dataset, markets)
        self.frames.setdefault(dataset, []).append(frame)

    def combined(self) -> dict[str, Any]:
        import polars as pl

        combined: dict[str, Any] = {}
        for dataset, frames in self.frames.items():
            try:
                combined[dataset] = pl.concat(frames, how="diagonal_relaxed")
            except Exception as exc:
                self.errors[dataset] = f"合并预览分片失败：{exc}"
        return combined


@dataclass
class _FactorState:
    """Collect single-day ``read_adj_factor`` responses for market in-session assets."""

    ports: Any
    # Keep only the requested overlap rows.  A provider may return a full
    # market frame, but the factor plan needs at most one row per asset.
    factor_rows: list[tuple[Any, Any, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)


def run_provider_preview(
    provider: str,
    *,
    directory: str | Path | None,
    data_home: str | Path | None,
    timeout: float = PREVIEW_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Read one bounded provider preview plus local factor evidence in a child.

    The child imports the provider and reads the preview frames; the parent
    only receives plain JSON coverage/factor findings and never imports user
    code.  Nothing is written to local storage during a preview.
    """
    payload = {
        **_payload(provider, directory),
        "data_home": None if data_home is None else str(Path(data_home)),
    }
    return _finish(
        run_isolated(
            _preview_child,
            payload,
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
        )
    )


def _preview_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import the provider, read bounded preview frames and assess coverage."""
    _prepare_child(payload)
    _mount_provider_private_site(payload["provider"])
    data_home = _bind_data_home(payload.get("data_home"))
    with isolated_cwd():
        return _preview_inside(payload, data_home)


def _manifest_window(dataset: str) -> tuple[str | None, str | None]:
    from quantide.data.datasets.schema import DatasetId

    try:
        from quantide.data.datasets.samples import load_manifest

        entry = load_manifest().datasets.get(cast(DatasetId, dataset))
    except Exception:
        return None, None
    if entry is None:
        return None, None
    return (
        str(entry.start) if getattr(entry, "start", None) else None,
        str(entry.end) if getattr(entry, "end", None) else None,
    )


def _sample_assets(dataset: str, markets: tuple[str, ...]) -> tuple[str, ...]:
    from quantide.data.datasets.schema import DatasetId

    try:
        from quantide.data.datasets.samples import read_sample

        frame = read_sample(cast(DatasetId, dataset))
    except Exception:
        return ()
    if frame.is_empty() or "asset" not in frame.columns:
        return ()
    assets = [str(asset) for asset in frame["asset"].drop_nulls().unique().to_list()]
    if markets:
        wanted = set(markets)
        assets = [asset for asset in assets if asset.rsplit(".", 1)[-1].upper() in wanted]
    return tuple(sorted(set(assets)))


def _iso_day(value: object) -> str | None:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return None


def _filter_preview_markets(frame: Any, dataset: str, markets: tuple[str, ...]) -> Any:
    import polars as pl

    if frame is None or frame.is_empty() or not markets:
        return frame
    from quantide.data.datasets.schema import exchange_for_market

    wanted = set(markets)
    asset_datasets = {
        "bars:1d",
        "bars:30m",
        "security_list",
        "adj_factor",
        "limit_price",
        "st_status",
    }
    if dataset in asset_datasets and "asset" in frame.columns:
        suffix = frame["asset"].cast(pl.Utf8).str.to_uppercase().str.split(".").list.last()
        return frame.filter(suffix.is_in(sorted(wanted)))
    if dataset == "calendar" and "exchange" in frame.columns:
        exchanges = {exchange_for_market(market).upper() for market in wanted} | wanted
        return frame.filter(
            pl.col("exchange").cast(pl.Utf8).str.to_uppercase().is_in(sorted(exchanges))
        )
    return frame


def _local_daily(data_home: str) -> tuple[Any | None, str | None]:
    try:
        from quantide.data.datasets.factor_history import factor_history

        return factor_history(data_home or None), None
    except Exception as exc:
        return None, f"读取本地日线失败：{type(exc).__name__}: {exc}"


def _parse_day(value: Any) -> dt.date | None:
    return dt.date.fromisoformat(value) if value else None


def _local_bounds(old_daily: Any) -> tuple[dt.date, dt.date] | None:
    if old_daily is None or old_daily.is_empty():
        return None
    if "_first" in old_daily.columns:
        return old_daily["_first"].min(), old_daily["_last"].max()
    dates = old_daily["date"].drop_nulls()
    if dates.is_empty():
        return None
    values = dates.unique().to_list()
    return min(values), max(values)


def _coverage_window(capability: Any, dataset: str) -> tuple[str | None, str | None]:
    """Return the intersection of the sample and capability windows.

    The sample manifest bounds every preview read so a provider declaring a
    multi-decade range can never turn the bounded pre-check into a full history
    fetch.  A disjoint synthetic window falls back to the declared bounds.
    """
    sample_start, sample_end = _manifest_window(dataset)
    cap_start = getattr(capability, "start", None)
    cap_end = getattr(capability, "end", None)
    if sample_start and cap_start:
        start = max(sample_start, cap_start)
    else:
        start = sample_start or cap_start
    if sample_end and cap_end:
        end = min(sample_end, cap_end)
    else:
        end = sample_end or cap_end
    if start and end and start > end:
        return cap_start, cap_end
    return start, end


def _coverage_assets(capability: Any, dataset: str) -> tuple[str, ...]:
    """Only the bounded sample assets are ever sent to a preview read."""
    if dataset in {"calendar"}:
        return ()
    if dataset == "security_list":
        return ()
    markets = tuple(sorted(capability.normalized_markets()))
    return _sample_assets(dataset, markets)


def _coverage_request(dataset: str, capability: Any) -> Any:
    from quantide.data.datasets.ports import DatasetRequest
    from quantide.data.datasets.schema import DatasetId

    markets = tuple(sorted(capability.normalized_markets()))
    start, end = _coverage_window(capability, dataset)
    assets = _coverage_assets(capability, dataset)
    return DatasetRequest(
        dataset=cast(DatasetId, dataset),
        markets=markets,
        assets=assets,
        start=start,
        end=end,
        interval=capability.interval,
    )


def _request_summary(request: Any, capability: Any) -> dict[str, Any]:
    return {
        "dataset": request.dataset,
        "markets": list(request.markets),
        "assets": list(request.assets),
        "start": request.start,
        "end": request.end,
        "interval": request.interval,
        "capability_start": getattr(capability, "start", None),
        "capability_end": getattr(capability, "end", None),
    }


def _capabilities_for(provider: Any, dataset: str) -> list[Any]:
    expected = {"bars:1d": "1d", "bars:30m": "30m"}.get(dataset)
    return [
        capability
        for capability in provider.capabilities
        if capability.dataset == dataset and (expected is None or capability.interval == expected)
    ]


def _collect_previews(provider: Any) -> _PreviewState:
    from quantide.data.datasets.schema import OPTIONAL_DATASETS, REQUIRED_DATASETS

    state = _PreviewState(ports=provider.ports())
    for dataset in (*REQUIRED_DATASETS, *OPTIONAL_DATASETS):
        capability = next(iter(_capabilities_for(provider, dataset)), None)
        if capability is None:
            continue
        state.collect(dataset, capability)
    return state


def _factor_request(day: str, assets: tuple[str, ...], markets: tuple[str, ...]) -> Any:
    from quantide.data.datasets.ports import DatasetRequest

    return DatasetRequest(
        dataset="adj_factor",
        markets=markets,
        assets=assets,
        start=day,
        end=day,
    )


def _scope_daily_to_markets(old_daily: Any | None, markets: frozenset[str]) -> Any | None:
    """Keep local daily rows whose asset belongs to ``markets``.

    Uses the same suffix rule as ``ports._assets_market_compatible`` so the
    factor preview never requests assets outside the adj_factor declaration.
    """
    if old_daily is None or old_daily.is_empty() or not markets:
        return old_daily
    if "asset" not in old_daily.columns:
        return old_daily
    import polars as pl

    suffix = (
        old_daily["asset"]
        .cast(pl.Utf8)
        .str.strip_chars()
        .str.to_uppercase()
        .str.split(".")
        .list.last()
    )
    return old_daily.filter(suffix.is_in(sorted(markets)))


def _collect_factor_frames(
    provider: Any,
    old_daily: Any | None,
    *,
    delisted_assets: set[str],
) -> _FactorState:
    from quantide.data.datasets.factor_switch import factor_request_groups

    state = _FactorState(ports=provider.ports())
    capability = next(iter(_capabilities_for(provider, "adj_factor")), None)
    if capability is None or old_daily is None:
        return state
    markets = capability.normalized_markets()
    old_daily = _scope_daily_to_markets(old_daily, markets)
    if old_daily is None or old_daily.is_empty():
        return state
    for day, grouped_assets in factor_request_groups(old_daily, delisted_assets=delisted_assets):
        compatible = _compatible_factor_assets(grouped_assets, markets)
        for offset in range(0, len(compatible), FACTOR_REQUEST_ASSET_LIMIT):
            assets = compatible[offset : offset + FACTOR_REQUEST_ASSET_LIMIT]
            _collect_factor_batch(state, day, assets, markets)
    return state


def _compatible_factor_assets(assets: tuple[str, ...], markets: frozenset[str]) -> tuple[str, ...]:
    from quantide.data.datasets.ports import _assets_market_compatible

    if _assets_market_compatible(assets, markets):
        return assets
    return tuple(asset for asset in assets if _assets_market_compatible((asset,), markets))


def _collect_factor_batch(
    state: _FactorState, day: str, assets: tuple[str, ...], markets: frozenset[str]
) -> None:
    if not assets:
        return
    request = _factor_request(day, assets, tuple(sorted(markets)))
    state.requests.append(
        {
            "dataset": request.dataset,
            "markets": list(request.markets),
            "assets": list(request.assets),
            "start": request.start,
            "end": request.end,
        }
    )
    try:
        frame = state.ports.read(request)
    except Exception as exc:
        state.errors.append(
            {
                "dataset": "adj_factor",
                "day": day,
                "code": type(exc).__name__,
                "message": str(exc)[:200],
            }
        )
        release_provider_memory(getattr(state.ports, "_provider", None))
        return
    if frame is not None and not frame.is_empty():
        state.factor_rows.extend(_factor_overlap_rows(frame, day, assets, markets))
    release_provider_memory(getattr(state.ports, "_provider", None))


def _factor_overlap_rows(
    frame: Any, day: str, assets: tuple[str, ...], markets: frozenset[str]
) -> list[tuple[Any, Any, Any]]:
    """Extract only exact requested overlap rows from one provider response."""
    import polars as pl

    if frame is None or frame.is_empty() or not {"date", "asset", "adjust"} <= set(frame.columns):
        return []
    try:
        selected = (
            _filter_preview_markets(frame, "adj_factor", tuple(sorted(markets)))
            .select(["date", "asset", "adjust"])
            .with_columns(
                pl.col("date").cast(pl.Date),
                pl.col("asset").cast(pl.Utf8),
                pl.col("adjust").cast(pl.Float64),
            )
            .filter(
                (pl.col("date") == dt.date.fromisoformat(day)) & pl.col("asset").is_in(list(assets))
            )
        )
    except Exception:
        return []
    return list(selected.iter_rows())


def _factor_error(plan: Any) -> str:
    if plan.ok:
        return ""
    return (
        "缺少最后重叠日的复权因子："
        + "、".join(plan.missing_overlap_assets)
        + "；无法完成因子换算，拒绝切换"
    )


def _factor_failure(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": message,
        "assets": [],
        "rewritten_rows": 0,
        "requests": [],
        "errors": [],
    }


def _factor_summary(
    old_daily: Any | None,
    local_error: str | None,
    state: _FactorState,
    *,
    delisted_assets: set[str],
) -> dict[str, Any]:
    if local_error:
        return _factor_failure(local_error)
    import polars as pl

    from quantide.data.datasets.factor_switch import FactorSwitchError, build_factor_plan

    new_frame = (
        pl.DataFrame(
            state.factor_rows,
            schema={"date": pl.Date, "asset": pl.Utf8, "adjust": pl.Float64},
            orient="row",
        )
        if state.factor_rows
        else pl.DataFrame(schema={"date": pl.Date, "asset": pl.Utf8, "adjust": pl.Float64})
    )
    try:
        counts = None
        if old_daily is not None and "_adjust_rows" in old_daily.columns:
            counts = dict(old_daily.select("asset", "_adjust_rows").iter_rows())
        plan = build_factor_plan(
            old_daily, new_frame, delisted_assets=delisted_assets, row_counts=counts
        )
        result = {"ok": plan.ok, "error": _factor_error(plan), **plan.as_dict()}
    except FactorSwitchError as exc:
        result = {"ok": False, "error": str(exc), "assets": [], "rewritten_rows": 0}
    result["requests"] = list(state.requests)
    result["errors"] = list(state.errors)
    return result


def _local_summary(old_daily: Any | None) -> dict[str, Any]:
    if old_daily is None or old_daily.is_empty():
        return {"rows": 0, "start": None, "end": None}
    bounds = _local_bounds(old_daily)
    rows = old_daily["_rows"].sum() if "_rows" in old_daily.columns else old_daily.height
    return {
        "rows": int(rows),
        "start": _iso_day(bounds[0]) if bounds else None,
        "end": _iso_day(bounds[1]) if bounds else None,
    }


def _local_security_list(data_home: str) -> Any | None:
    try:
        from quantide.data.datasets.store import read_security_list

        return read_security_list(data_home or None)
    except Exception:
        return None


def _assess_coverage(
    provider: Any,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from quantide.data.datasets.provider_coverage import assess_provider_coverage

    try:
        state = _collect_previews(provider)
        preview_frames = state.combined()
    except Exception as exc:
        raise _PreviewError(f"{type(exc).__name__}: {exc}") from exc
    coverage = assess_provider_coverage(
        provider.provider_id,
        provider.capabilities,
        preview_frames,
        preview_errors=state.errors,
        unavailable_reasons=dict(provider.unavailable_reasons),
    )
    return coverage, list(state.requests)


class _PreviewError(RuntimeError):
    """A coverage collection failure returned as a structured preview result."""


def _assess_factor(
    provider: Any, data_home: str, old_daily: Any | None, local_error: str | None
) -> dict[str, Any]:
    from quantide.data.datasets.factor_switch import delisted_assets_from_security_list

    capability = next(iter(_capabilities_for(provider, "adj_factor")), None)
    markets = capability.normalized_markets() if capability is not None else frozenset()
    scoped_daily = _scope_daily_to_markets(old_daily, markets)
    if (
        scoped_daily is not None
        and "_invalid" in scoped_daily.columns
        and scoped_daily["_invalid"].any()
    ):
        return _factor_failure("本地复权因子存在非正或非有限值，无法换算")
    bounds = _local_bounds(old_daily)
    latest = bounds[1] if bounds else None
    delisted = delisted_assets_from_security_list(_local_security_list(data_home), latest)
    state = _collect_factor_frames(provider, scoped_daily, delisted_assets=delisted)
    return _factor_summary(scoped_daily, local_error, state, delisted_assets=delisted)


def _prepare_preview_provider(
    payload: dict[str, Any],
) -> tuple[Any, dict[str, Any]] | dict[str, Any]:
    """Resolve the provider, apply its declared env only, and validate metadata."""
    from quantide.data.datasets.discovery import provider_metadata
    from quantide.data.datasets.provider_env import missing_environment_error
    from quantide.service.provider_runner import _apply_child_provider_env, _resolve_child_provider

    provider = _resolve_child_provider(payload["provider"], payload.get("directory"))
    if provider is None:
        message = f"找不到 Provider：{payload['provider']}"
        return {"status": "error", "code": "invalid_request", "message": message}
    _apply_child_provider_env(payload, provider)
    metadata = provider_metadata(provider).as_dict()
    blocked = missing_environment_error(provider, metadata)
    return blocked if blocked is not None else (provider, metadata)


def _preview_inside(payload: dict[str, Any], data_home: str) -> dict[str, Any]:
    prepared = _prepare_preview_provider(payload)
    if isinstance(prepared, dict):
        return prepared
    provider, metadata = prepared
    old_daily, local_error = _local_daily(data_home)
    try:
        coverage, coverage_requests = _assess_coverage(provider)
    except _PreviewError as exc:
        return {
            "status": "error",
            "code": "preview_failed",
            "message": str(exc),
            "metadata": metadata,
        }
    factor_summary = _assess_factor(provider, data_home, old_daily, local_error)
    summary = {
        "status": "ok",
        "metadata": metadata,
        "coverage": coverage,
        "factor": factor_summary,
        "local": _local_summary(old_daily),
        "coverage_requests": coverage_requests,
        "error_summary": _error_summary(
            provider.provider_id,
            coverage.get("markets") or [],
            old_daily,
            factor_summary.get("errors") or [],
        ),
    }
    _log_preview_errors(summary)
    return summary


def _error_summary(
    provider_id: str,
    markets: Any,
    old_daily: Any | None,
    factor_errors: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return redacted structured preview diagnostics (dataset/day + error only)."""
    bounds = _local_bounds(old_daily)
    window = {"start": bounds[0].isoformat(), "end": bounds[1].isoformat()} if bounds else {}
    return [
        {
            "phase": "factor",
            "provider_id": provider_id,
            "dataset": str(item.get("dataset") or "adj_factor"),
            "markets": list(markets),
            "day": item.get("day"),
            "window": window,
            "error_type": str(item.get("code") or ""),
            "message": str(item.get("message") or "")[:200],
        }
        for item in factor_errors
    ]


def _log_preview_errors(summary: Mapping[str, Any]) -> None:
    """Log structured preview failures without secrets or URL query strings."""
    errors = summary.get("error_summary") or []
    if not errors:
        return
    try:
        from loguru import logger

        logger.warning("provider preview error summary: {}", errors)
    except Exception:
        return


__all__ = ["PREVIEW_TIMEOUT_SECONDS", "run_provider_preview"]
