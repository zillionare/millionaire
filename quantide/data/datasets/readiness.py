"""Consumer-side dataset readiness: declarations, sources and routing.

A backtest or research run must fail loudly when a dataset it needs has no
usable source or no local coverage, and market routing must never fall back to
another provider silently.  The scoped run checks resolve the *effective*
symbols, markets, window and interval first (see
:mod:`quantide.service.run_readiness`); this module answers the dataset-level
question for that scope.  Local file coverage lives in
:mod:`quantide.data.datasets.coverage`.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import polars as pl

from quantide.data.datasets.coverage import (
    EXTRA_LOCAL_PATHS,
    LOCAL_PATHS,
    ReadinessGap,
    active_markets,
    coverage_summary,
    local_coverage_gaps,
    local_has_data,
    resolve_data_home,
    security_list_markets,
)
from quantide.data.datasets.registry import (
    USABLE_STATUSES,
    ProviderRegistryError,
    RegistryState,
    enable_key,
    load_registry,
    provider_dir,
    sample_gate,
    source_hash_for,
    stale_reason,
)
from quantide.data.datasets.schema import (
    CORE_DATASETS,
    DatasetId,
    market_for_asset,
    normalize_market,
    schema_for,
)
from quantide.data.fetchers.capabilities import SOURCE_CAPABILITIES

#: Canonical dataset -> dataset name published by the built-in adapters.
BUILTIN_DATASET_NAMES: dict[DatasetId, str] = {
    "calendar": "calendar",
    "security_list": "stock_list",
    "bars:1d": "daily_bars",
    "bars:30m": "minute_5_15_30_60",
    "st_status": "st_info",
    "limit_price": "limit_price",
    "adj_factor": "adjust_factor",
}

#: Built-in adapters the real sync pipeline uses regardless of ``data_source``.
BUILTIN_OWNERS: dict[DatasetId, str] = {"bars:30m": "baostock"}


class DatasetNotReady(RuntimeError):
    """A required dataset has no enabled source or no local coverage."""

    #: The CLI maps this to the documented "insufficient data" envelope.
    cli_diagnostic_code = "INSUFFICIENT_DATA"

    def __init__(self, message: str, report: ReadinessReport | None = None) -> None:
        super().__init__(message)
        self.report = report


@dataclass(frozen=True)
class ReadinessReport:
    """Per-dataset and per-market readiness for one run."""

    required: tuple[DatasetId, ...] = ()
    gaps: tuple[ReadinessGap, ...] = field(default_factory=tuple)
    checked_markets: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    #: Non-blocking data-quality warnings, such as missing ST flags.
    warnings: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.gaps

    def as_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "required": list(self.required),
            "checked_markets": list(self.checked_markets),
            "sources": list(self.sources),
            "warnings": list(self.warnings),
            "gaps": [gap.as_dict() for gap in self.gaps],
        }


def _daily_st_warning_for_frame(frame: pl.DataFrame, request: Any) -> list[str]:
    from quantide.data.datasets.coverage import _filter_scope

    frame = _filter_scope(frame, request)
    if frame.is_empty():
        return []
    if "is_st" not in frame.columns:
        return [
            "bars:1d 本地数据缺少 is_st（或全为空）："
            "回测无法排除 ST，策略与实际投资行为可能不一致。"
        ]
    nulls = int(frame["is_st"].null_count())
    if nulls == 0:
        return []
    if nulls < frame.height:
        return ["bars:1d 部分行的 is_st 为空：回测无法排除 ST，策略与实际投资行为可能不一致。"]
    return [
        "bars:1d 本地数据缺少 is_st（或全为空）：回测无法排除 ST，策略与实际投资行为可能不一致。"
    ]


def daily_st_warnings(
    *,
    assets: tuple[str, ...] = (),
    markets: tuple[str, ...] = (),
    start: dt.date | None = None,
    end: dt.date | None = None,
    home: str | Path | None = None,
) -> list[str]:
    """Warn when local daily bars cannot provide ST flags for the run scope."""
    from quantide.data.datasets.coverage import (
        LOCAL_PATHS,
        CoverageRequest,
        _read_window,
        _window_files,
    )
    from quantide.data.datasets.schema import normalize_market

    if start is None or end is None:
        return []
    root = resolve_data_home(home)
    request = CoverageRequest(
        dataset="bars:1d",
        home=root,
        assets=tuple(dict.fromkeys(str(asset).upper() for asset in assets if str(asset).strip())),
        markets=tuple(normalize_market(market) for market in markets),
        start=start,
        end=end,
    )
    files = _window_files(root / LOCAL_PATHS["bars:1d"], start, end)
    if not files:
        return []
    frame, _corrupt = _read_window(files, ("is_st",), "date", request)
    if frame is None or frame.is_empty():
        return []
    return _daily_st_warning_for_frame(frame, request)


def declared_datasets(strategy_class: type | None) -> tuple[DatasetId, ...]:
    """Read a strategy's ``REQUIRED_DATASETS`` declaration, if any."""
    if strategy_class is None:
        return ()
    declared = getattr(strategy_class, "REQUIRED_DATASETS", ()) or ()
    return tuple(declared)


def markets_for_assets(assets: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted({market_for_asset(asset) for asset in assets}))


def _interval_of(dataset: DatasetId) -> str | None:
    return "1d" if dataset == "bars:1d" else ("30m" if dataset == "bars:30m" else None)


def _gap(
    code: str,
    dataset: DatasetId,
    *,
    market: str | None = None,
    message: str = "",
    remedy: str = "",
    start: dt.date | None = None,
    end: dt.date | None = None,
) -> ReadinessGap:
    return ReadinessGap(
        code=code,
        dataset=dataset,
        market=market,
        start=start,
        end=end,
        message=message,
        remedy=remedy,
    )


def routing_gaps(
    state: RegistryState,
    dataset: DatasetId,
    markets: tuple[str, ...],
) -> list[ReadinessGap]:
    """Every market must have its own enabled provider; no fallback, no skip."""
    return [
        _gap(
            "no_enabled_provider",
            dataset,
            market=market,
            message=(
                f"{enable_key(dataset, market, _interval_of(dataset))} 没有启用的 Provider；"
                "不会自动换源或跳过该市场"
            ),
            remedy=f"millionaire provider enable <id> --dataset {dataset} --market {market}",
        )
        for market in markets
        if enable_key(dataset, market, _interval_of(dataset)) not in state.enabled
    ]


def _builtin_source(dataset: DatasetId, configured: str) -> str:
    return BUILTIN_OWNERS.get(dataset, configured)


def _builtin_covers(source: str, dataset: DatasetId, market: str) -> bool:
    capability = SOURCE_CAPABILITIES.get(source)
    name = BUILTIN_DATASET_NAMES.get(dataset)
    return bool(
        capability and name and name in capability.datasets and market in capability.exchanges
    )


def _capability_covers(record: Any, dataset: DatasetId, market: str, interval: str | None) -> bool:
    for capability in record.capabilities:
        if capability.dataset != dataset or not capability.covers(market):
            continue
        if interval is not None and capability.interval not in (None, interval):
            continue
        return True
    return False


def _provider_stale_reason(provider_id: str, record: Any, sample: tuple[Any, ...]) -> str | None:
    version, digest, checker, problem = sample
    if problem is not None:
        return str(problem)
    recorded_path = str(getattr(record, "source_path", "") or "").strip()
    path = Path(recorded_path) if recorded_path else (provider_dir() / f"{provider_id}.py")
    if not path.is_file():
        # R-14: a missing source cannot be re-fingerprinted, so it is STALE, not
        # "current" by comparing the record against itself.  Matches
        # ``_require_current_pass`` which refuses the same case.
        return "Provider 源文件不存在，无法确认当前指纹（STALE）"
    source_hash = source_hash_for(path)
    return stale_reason(
        record,
        source_hash=source_hash,
        sample_version=str(version),
        sample_digest=str(digest),
        checker_version=str(checker),
        capabilities=record.capabilities,
    )


def _provider_gap(
    state: RegistryState,
    provider_id: str,
    dataset: DatasetId,
    market: str,
    interval: str | None,
    sample: tuple[Any, ...],
    sources: list[str],
) -> ReadinessGap | None:
    record = state.providers.get(provider_id)
    if record is None:
        return _gap(
            "provider_missing",
            dataset,
            market=market,
            message=f"{dataset}|{market}|{interval or '-'} 指向未注册的 Provider {provider_id}",
            remedy="millionaire provider check <id> && millionaire provider register <id>",
        )
    if record.status not in USABLE_STATUSES:
        return _gap(
            "provider_not_pass",
            dataset,
            market=market,
            message=(
                f"Provider {provider_id} 当前状态为 {record.status}，"
                "只有 PASS 或已接受轻微差异（ACCEPTED）可运行"
            ),
            remedy=f"millionaire provider check {provider_id} --json",
        )
    if not _capability_covers(record, dataset, market, interval):
        return _gap(
            "provider_capability_mismatch",
            dataset,
            market=market,
            message=f"Provider {provider_id} 未声明覆盖 {dataset} 的 {market} 市场",
            remedy=(
                f"millionaire provider enable {provider_id} --dataset {dataset} --market {market}"
            ),
        )
    reason = _provider_stale_reason(provider_id, record, sample)
    if reason is not None:
        return _gap(
            "provider_stale",
            dataset,
            market=market,
            message=f"Provider {provider_id} 的结论已过期（STALE）：{reason}",
            remedy=f"millionaire provider check {provider_id} --json 后重新 register",
        )
    sources.append(f"provider:{provider_id}")
    return None


def _builtin_gap(dataset: DatasetId, market: str, source: str) -> ReadinessGap:
    capability = SOURCE_CAPABILITIES.get(source)
    name = BUILTIN_DATASET_NAMES.get(dataset)
    serves_dataset = bool(capability and name and name in capability.datasets)
    if capability is None:
        code = "no_enabled_provider"
        detail = f"没有可用的内置数据源（当前配置：{source or '未配置'}）"
    elif not serves_dataset:
        code = "source_missing_dataset"
        detail = f"内置数据源 {source} 不提供 {dataset}"
    else:
        code = "source_missing_market"
        detail = f"内置数据源 {source} 不覆盖 {dataset} 的 {market} 市场"
    return _gap(
        code,
        dataset,
        market=market,
        message=f"{detail}；不会自动换源或跳过该市场",
        remedy=(
            "切换到支持该数据集的来源，或启用扩展 Provider："
            f"millionaire provider enable <id> --dataset {dataset} --market {market}"
        ),
    )


def _configured_source(source: str | None) -> str:
    if source is not None and str(source).strip():
        return str(source).strip().lower()
    from quantide.config.settings import get_data_source

    return str(get_data_source() or "").strip().lower()


def source_gaps(
    state: RegistryState,
    dataset: DatasetId,
    markets: tuple[str, ...],
    interval: str | None = None,
    *,
    source: str | None = None,
    sample: tuple[Any, ...] | None = None,
    sources: list[str] | None = None,
) -> list[ReadinessGap]:
    """Check that each market slice has a current source.

    An explicitly enabled extension provider always owns its key.  When no key
    is enabled, the configured built-in adapter is the source only for the
    datasets it actually publishes; an empty extension registry therefore
    neither passes by itself nor rejects a normal wizard installation.
    """
    resolved = _configured_source(source)
    sample_value = sample if sample is not None else sample_gate()
    labels = sources if sources is not None else []
    gaps: list[ReadinessGap] = []
    for market in markets:
        owner = state.enabled.get(enable_key(dataset, market, interval))
        if owner is not None:
            gap = _provider_gap(state, owner, dataset, market, interval, sample_value, labels)
            if gap is not None:
                gaps.append(gap)
            continue
        builtin = _builtin_source(dataset, resolved)
        if _builtin_covers(builtin, dataset, market):
            labels.append(f"builtin:{builtin}")
            continue
        gaps.append(_builtin_gap(dataset, market, builtin))
    return gaps


def completeness_gaps(
    state: RegistryState,
    markets: tuple[str, ...],
    datasets: tuple[DatasetId, ...] = CORE_DATASETS,
) -> list[ReadinessGap]:
    """Report which core datasets are not covered for the markets in play."""
    return [
        _gap(
            "missing_dataset",
            dataset,
            message=f"{dataset} 在 {','.join(markets)} 没有启用的 Provider",
            remedy="millionaire provider list / provider register <id>",
        )
        for dataset in datasets
        if len(routing_gaps(state, dataset, markets)) == len(markets)
    ]


@dataclass(frozen=True)
class _RunScope:
    """Resolved run inputs shared by every per-dataset check."""

    required: tuple[DatasetId, ...]
    assets: tuple[str, ...]
    markets: tuple[str, ...]
    start: dt.date | None
    end: dt.date | None
    home: str | Path | None
    registry: RegistryState


def _resolve_scope(
    assets: list[str] | tuple[str, ...],
    markets: tuple[str, ...] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    resolved_assets = tuple(
        dict.fromkeys(str(asset).strip() for asset in assets if str(asset).strip())
    )
    if markets is not None:
        resolved_markets = tuple(dict.fromkeys(normalize_market(market) for market in markets))
    elif resolved_assets:
        resolved_markets = markets_for_assets(resolved_assets)
    else:
        resolved_markets = ()
    return resolved_assets, resolved_markets


def _unresolved_gap(
    required: tuple[DatasetId, ...],
    start: dt.date,
    end: dt.date,
    reason: str,
) -> ReadinessGap:
    return _gap(
        "unresolved_universe",
        required[0] if required else "security_list",
        start=start,
        end=end,
        message=reason or "无法从配置核实本次回测涉及的标的池/市场；不会默认 SH",
        remedy="显式填写证券代码/股票池，或先同步证券主数据/指数成分",
    )


def _dataset_gaps(
    dataset: DatasetId,
    scope: _RunScope,
    source: str | None,
    sample: tuple[Any, ...],
    sources: list[str],
) -> list[ReadinessGap]:
    gaps = source_gaps(
        scope.registry,
        dataset,
        scope.markets,
        _interval_of(dataset),
        source=source,
        sample=sample,
        sources=sources,
    )
    gaps.extend(
        local_coverage_gaps(
            dataset,
            assets=scope.assets,
            markets=scope.markets,
            start=scope.start,
            end=scope.end,
            home=scope.home,
        )
    )
    return gaps


@dataclass(frozen=True)
class _CheckRequest:
    """The caller's readiness question before the scope is normalised."""

    required: tuple[DatasetId, ...]
    assets: list[str] | tuple[str, ...]
    markets: tuple[str, ...] | None
    start: dt.date | None
    end: dt.date | None
    home: str | Path | None
    state: RegistryState | None
    source: str | None
    unresolved_reason: str


def check_readiness(
    *,
    required: tuple[DatasetId, ...] = CORE_DATASETS,
    assets: list[str] | tuple[str, ...] = (),
    markets: tuple[str, ...] | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
    interval: str | None = None,
    home: str | Path | None = None,
    state: RegistryState | None = None,
    source: str | None = None,
    unresolved_reason: str = "",
) -> ReadinessReport:
    """Combine source and local-coverage checks for one effective run scope.

    ``markets`` is never defaulted.  A scoped run (``start``/``end`` given)
    without a resolved market set fails instead of assuming ``SH``.
    """
    del interval  # each dataset has its own immutable bar interval
    return _evaluate(
        _CheckRequest(
            required=required,
            assets=assets,
            markets=markets,
            start=start,
            end=end,
            home=home,
            state=state,
            source=source,
            unresolved_reason=unresolved_reason,
        )
    )


def _registry_gap(request: _CheckRequest, exc: ProviderRegistryError) -> ReadinessReport:
    """Report an unreadable registry as a gap instead of an unclassified error.

    Readiness already has a "fail with a remedy" shape, so a corrupt
    ``registry.json`` must not escape as a bare exception that a CLI command or
    a page has to classify on its own.
    """
    dataset = request.required[0] if request.required else "security_list"
    return ReadinessReport(
        required=request.required,
        gaps=(
            _gap(
                "provider_registry_corrupt",
                dataset,
                start=request.start,
                end=request.end,
                message=str(exc),
                remedy="检查、修复或重置注册表文件 registry.json（providers 配置）后重试",
            ),
        ),
    )


def _evaluate(request: _CheckRequest) -> ReadinessReport:
    resolved_assets, resolved_markets = _resolve_scope(request.assets, request.markets)
    try:
        registry = request.state if request.state is not None else load_registry()
    except ProviderRegistryError as exc:
        return _registry_gap(request, exc)
    scope = _RunScope(
        required=request.required,
        assets=resolved_assets,
        markets=resolved_markets,
        start=request.start,
        end=request.end,
        home=request.home,
        registry=registry,
    )
    sample = sample_gate()
    sources: list[str] = []
    gaps: list[ReadinessGap] = []
    if request.start is not None and request.end is not None and not resolved_markets:
        gaps.append(
            _unresolved_gap(request.required, request.start, request.end, request.unresolved_reason)
        )
    for dataset in request.required:
        gaps.extend(_dataset_gaps(dataset, scope, request.source, sample, sources))
    warnings: list[str] = []
    if "bars:1d" in request.required:
        warnings.extend(
            daily_st_warnings(
                assets=resolved_assets,
                markets=resolved_markets,
                start=request.start,
                end=request.end,
                home=request.home,
            )
        )
    return ReadinessReport(
        required=request.required,
        gaps=tuple(gaps),
        checked_markets=resolved_markets,
        sources=tuple(dict.fromkeys(sources)),
        warnings=tuple(warnings),
    )


def require_ready(report: ReadinessReport) -> None:
    """Raise a single diagnostic listing every gap and its remedy."""
    if report.ready:
        if report.warnings:
            from loguru import logger

            for warning in report.warnings:
                logger.warning(warning)
        return
    parts = []
    for gap in report.gaps:
        scope: str = gap.dataset
        if gap.market:
            scope += f"[{gap.market}]"
        if gap.asset:
            scope += f"[{gap.asset}]"
        detail = f"{gap.code}:{scope}"
        if gap.message:
            detail += f"（{gap.message}）"
        if gap.remedy:
            detail += f"；补齐：{gap.remedy}"
        parts.append(detail)
    raise DatasetNotReady("所需数据集未就绪：" + "；".join(parts), report)


def require_strategy_ready(
    strategy_class: type | None,
    *,
    assets: list[str] | tuple[str, ...] = (),
    markets: tuple[str, ...] | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
    interval: str | None = None,
    home: str | Path | None = None,
    state: RegistryState | None = None,
    source: str | None = None,
) -> ReadinessReport:
    """Fail a backtest/research run when a declared dataset is not usable.

    A strategy that declares nothing (every pre-v0.5 strategy) is not gated:
    the declaration is the opt-in, so this never retroactively blocks an
    existing strategy.  Callers with a resolved config should use
    :func:`quantide.service.run_readiness.require_run_ready` instead.
    """
    required = declared_datasets(strategy_class)
    if not required:
        return ReadinessReport(required=())
    scope: dict[str, Any] = {
        "required": required,
        "assets": assets,
        "markets": markets,
        "start": start,
        "end": end,
        "interval": interval,
        "home": home,
        "state": state,
        "source": source,
    }
    report = check_readiness(**scope)
    require_ready(report)
    return report


def empty_required_frame(dataset: DatasetId) -> pl.DataFrame:
    return pl.DataFrame(schema=dict(schema_for(dataset).columns))


__all__ = [
    "EXTRA_LOCAL_PATHS",
    "LOCAL_PATHS",
    "DatasetNotReady",
    "ReadinessGap",
    "ReadinessReport",
    "active_markets",
    "check_readiness",
    "completeness_gaps",
    "coverage_summary",
    "declared_datasets",
    "empty_required_frame",
    "local_coverage_gaps",
    "local_has_data",
    "markets_for_assets",
    "require_ready",
    "require_strategy_ready",
    "resolve_data_home",
    "routing_gaps",
    "security_list_markets",
    "source_gaps",
]
