"""Isolated bounded preview for provider coverage and factor rebase planning.

Runs in a child process so user/AI provider code is never imported by the web
or sync parent.  Only plain JSON findings cross the process boundary.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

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


@dataclass
class _PreviewState:
    """Accumulate bounded preview frames while a capability list is read."""

    old_daily: Any
    ports: Any
    frames: dict[str, list[Any]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    factor_frames: list[Any] = field(default_factory=list)
    overlap_window: tuple[str, str] | None = None

    def collect(self, dataset: str, capability: Any) -> None:
        request, window = _preview_request(dataset, capability, self.old_daily)
        if dataset == "bars:1d" and window is not None:
            self.overlap_window = window
        try:
            frame = self.ports.read(request)
        except Exception as exc:  # provider read failure becomes a finding
            self.errors[dataset] = f"{type(exc).__name__}: {exc}"
            return
        if frame is None:
            return
        markets = tuple(sorted(capability.normalized_markets()))
        frame = _filter_preview_markets(frame, dataset, markets)
        if frame.is_empty():
            return
        self.frames.setdefault(dataset, []).append(frame)
        if dataset == "bars:1d" and window is not None:
            self.factor_frames.append(frame)

    def combined(self) -> dict[str, Any]:
        import polars as pl

        combined: dict[str, Any] = {}
        for dataset, frames in self.frames.items():
            try:
                combined[dataset] = pl.concat(frames, how="diagonal_relaxed")
            except Exception as exc:
                self.errors[dataset] = f"合并预览分片失败：{exc}"
        return combined


def run_provider_preview(
    provider: str,
    *,
    directory: str | Path | None,
    data_home: str | Path | None,
    timeout: float = PREVIEW_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Read one bounded provider preview plus local overlap evidence in a child.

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
    if dataset in {"bars:1d", "bars:30m", "security_list"} and "asset" in frame.columns:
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
        from quantide.data.datasets.store import read_daily_bars

        return read_daily_bars(data_home or None), None
    except Exception as exc:
        return None, f"读取本地日线失败：{type(exc).__name__}: {exc}"


def _parse_day(value: Any) -> dt.date | None:
    return dt.date.fromisoformat(value) if value else None


def _local_date_bounds(old_daily: Any) -> tuple[dt.date, dt.date] | None:
    if old_daily is None or old_daily.is_empty():
        return None
    dates = old_daily["date"].drop_nulls()
    if dates.is_empty():
        return None
    values = dates.unique().to_list()
    return min(values), max(values)


def _has_adjust(old_daily: Any) -> bool:
    return (
        old_daily is not None
        and "adjust" in old_daily.columns
        and old_daily["adjust"].drop_nulls().len() > 0
    )


def _overlap_assets(old_daily: Any, start: dt.date, end: dt.date) -> tuple[str, ...]:
    import polars as pl

    in_window = old_daily.filter((pl.col("date") >= start) & (pl.col("date") <= end))
    return tuple(sorted({str(asset) for asset in in_window["asset"].unique().to_list()}))


def _overlap_preview_plan(
    capability: Any,
    old_daily: Any | None,
    dataset: str,
    start: dt.date | None,
    end: dt.date | None,
    local_bounds: tuple[dt.date, dt.date],
) -> tuple[str | None, str | None, tuple[str, ...], tuple[str, str] | None] | None:
    if not _has_adjust(old_daily):
        return None
    local_min, local_max = local_bounds
    cap_start = _parse_day(capability.start)
    cap_end = _parse_day(capability.end)
    overlap_start = max(local_min, cap_start) if cap_start else local_min
    overlap_end = min(local_max, cap_end) if cap_end else local_max
    if overlap_start <= overlap_end:
        assets = _overlap_assets(old_daily, overlap_start, overlap_end)
        window = (overlap_start.isoformat(), overlap_end.isoformat())
        return window[0], window[1], assets, window
    # No overlap with local history: still read a bounded sample for the
    # coverage check, but the factor gate will refuse.
    markets = tuple(sorted(capability.normalized_markets()))
    assets = _sample_assets(dataset, markets)
    return (
        start.isoformat() if start else capability.start,
        end.isoformat() if end else capability.end,
        assets,
        None,
    )


def _bars_preview_plan(
    capability: Any,
    old_daily: Any | None,
    *,
    dataset: str,
) -> tuple[str | None, str | None, tuple[str, ...], tuple[str, str] | None]:
    """Choose the preview window/assets for one bars capability.

    Returns ``(start, end, assets, factor_window)``.  ``factor_window`` is set
    only when a valid local-overlap window exists for factor rebasing.
    """
    markets = tuple(sorted(capability.normalized_markets()))
    sample_start, sample_end = _manifest_window(dataset)
    start = _parse_day(capability.start) or _parse_day(sample_start)
    end = _parse_day(capability.end) or _parse_day(sample_end)
    local_bounds = _local_date_bounds(old_daily)
    if local_bounds is not None:
        overlap = _overlap_preview_plan(capability, old_daily, dataset, start, end, local_bounds)
        if overlap is not None:
            return overlap
        start = start or local_bounds[0]
        end = end or local_bounds[1]
    assets = _sample_assets(dataset, markets)
    return (
        start.isoformat() if start else capability.start,
        end.isoformat() if end else capability.end,
        assets,
        None,
    )


def _capabilities_for(provider: Any, dataset: str) -> list[Any]:
    expected = {"bars:1d": "1d", "bars:30m": "30m"}.get(dataset)
    return [
        capability
        for capability in provider.capabilities
        if capability.dataset == dataset and (expected is None or capability.interval == expected)
    ]


def _preview_request(
    dataset: str, capability: Any, old_daily: Any | None
) -> tuple[Any, tuple[str, str] | None]:
    from quantide.data.datasets.ports import DatasetRequest
    from quantide.data.datasets.schema import DatasetId

    markets = tuple(sorted(capability.normalized_markets()))
    if dataset.startswith("bars:"):
        start, end, assets, factor_window = _bars_preview_plan(
            capability, old_daily, dataset=dataset
        )
    else:
        sample_start, sample_end = _manifest_window(dataset)
        start = capability.start or sample_start
        end = capability.end or sample_end
        assets = ()
        factor_window = None
    request = DatasetRequest(
        dataset=cast(DatasetId, dataset),
        markets=markets,
        assets=assets,
        start=start,
        end=end,
        interval=capability.interval,
    )
    return request, factor_window


def _collect_previews(provider: Any, old_daily: Any | None) -> _PreviewState:
    from quantide.data.datasets.schema import CORE_DATASETS

    state = _PreviewState(old_daily=old_daily, ports=provider.ports())
    for dataset in CORE_DATASETS:
        for capability in _capabilities_for(provider, dataset):
            state.collect(dataset, capability)
    return state


def _factor_preview_frame(factor_frames: list[Any], overlap_window: tuple[str, str] | None) -> Any:
    import polars as pl

    if not factor_frames or overlap_window is None:
        return None
    start, end = overlap_window
    frame = pl.concat(factor_frames, how="diagonal_relaxed")
    return frame.filter(
        pl.col("date")
        .cast(pl.Date)
        .is_between(dt.date.fromisoformat(start), dt.date.fromisoformat(end))
    )


def _factor_error(plan: Any) -> str:
    if plan.ok:
        return ""
    return (
        "缺少与本地历史日线重叠的复权因子："
        + "、".join(plan.missing_overlap_assets)
        + "；没有重叠窗口时无法完成因子换算，拒绝切换"
    )


def _factor_summary(
    old_daily: Any | None,
    local_error: str | None,
    factor_frames: list[Any],
    overlap_window: tuple[str, str] | None,
) -> dict[str, Any]:
    if local_error:
        return {"ok": False, "error": local_error, "assets": [], "rewritten_rows": 0}
    from quantide.data.datasets.factor_switch import FactorSwitchError, build_factor_plan

    new_frame = _factor_preview_frame(factor_frames, overlap_window)
    try:
        plan = build_factor_plan(old_daily, new_frame)
        return {"ok": plan.ok, "error": _factor_error(plan), **plan.as_dict()}
    except FactorSwitchError as exc:
        return {"ok": False, "error": str(exc), "assets": [], "rewritten_rows": 0}


def _local_summary(old_daily: Any | None) -> dict[str, Any]:
    if old_daily is None or old_daily.is_empty():
        return {"rows": 0, "start": None, "end": None}
    return {
        "rows": int(old_daily.height),
        "start": _iso_day(old_daily["date"].min()),
        "end": _iso_day(old_daily["date"].max()),
    }


def _preview_inside(payload: Mapping[str, Any], data_home: str) -> dict[str, Any]:
    from quantide.data.datasets.discovery import provider_metadata
    from quantide.data.datasets.provider_coverage import assess_provider_coverage
    from quantide.service.provider_runner import _resolve_child_provider

    provider = _resolve_child_provider(payload["provider"], payload.get("directory"))
    if provider is None:
        message = f"找不到 Provider：{payload['provider']}"
        return {"status": "error", "code": "invalid_request", "message": message}
    metadata = provider_metadata(provider).as_dict()
    old_daily, local_error = _local_daily(data_home)
    try:
        state = _collect_previews(provider, old_daily)
        preview_frames = state.combined()
    except Exception as exc:
        return {
            "status": "error",
            "code": "preview_failed",
            "message": f"{type(exc).__name__}: {exc}",
            "metadata": metadata,
        }
    coverage = assess_provider_coverage(
        provider.provider_id,
        provider.capabilities,
        preview_frames,
        preview_errors=state.errors,
    )
    factor_summary = _factor_summary(
        old_daily, local_error, state.factor_frames, state.overlap_window
    )
    return {
        "status": "ok",
        "metadata": metadata,
        "coverage": coverage,
        "factor": factor_summary,
        "local": _local_summary(old_daily),
    }


__all__ = ["PREVIEW_TIMEOUT_SECONDS", "run_provider_preview"]
