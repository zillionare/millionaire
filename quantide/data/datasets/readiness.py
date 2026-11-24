"""Consumer-side dataset readiness: declarations, completeness and routing.

A backtest or research run must fail loudly when a dataset it needs is not
covered, and market routing must never fall back to another provider silently.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import polars as pl

from quantide.data.datasets.registry import (
    RegistryState,
    enable_key,
    load_registry,
)
from quantide.data.datasets.schema import (
    CORE_DATASETS,
    DatasetId,
    market_for_asset,
    schema_for,
)

#: Where each dataset's local data lives, relative to the data home.
LOCAL_PATHS: dict[DatasetId, str] = {
    "calendar": "data/calendar.parquet",
    "security_list": "data/stock_list.parquet",
    "bars:1d": "data/bars/daily",
    "bars:30m": "data/bars/minute30",
    "st_status": "data/aux/st_status",
    "limit_price": "data/limit_price",
    "adj_factor": "data/aux/adj_factor",
    "security_history": "data/aux/security_history",
}


class DatasetNotReady(RuntimeError):
    """A required dataset has no enabled provider or no local coverage."""


@dataclass(frozen=True)
class ReadinessGap:
    """One reason a run cannot start, with the command that fixes it."""

    code: str
    dataset: DatasetId
    market: str | None = None
    message: str = ""
    remedy: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "dataset": self.dataset,
            "market": self.market,
            "message": self.message,
            "remedy": self.remedy,
        }


@dataclass(frozen=True)
class ReadinessReport:
    """Per-dataset and per-market readiness for one run."""

    required: tuple[DatasetId, ...] = ()
    gaps: tuple[ReadinessGap, ...] = field(default_factory=tuple)
    checked_markets: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.gaps

    def as_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "required": list(self.required),
            "checked_markets": list(self.checked_markets),
            "gaps": [gap.as_dict() for gap in self.gaps],
        }


def _local_has_data(dataset: DatasetId, home: str | Path | None) -> bool:
    if home is None:
        from quantide.config.settings import get_data_home

        root = Path(get_data_home())
    else:
        root = Path(home)
    target = root / LOCAL_PATHS[dataset]
    if target.suffix == ".parquet":
        return target.exists() and target.stat().st_size > 0
    return target.is_dir() and any(target.rglob("*.parquet"))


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


def routing_gaps(
    state: RegistryState,
    dataset: DatasetId,
    markets: tuple[str, ...],
) -> list[ReadinessGap]:
    """Every market must have its own enabled provider; no fallback, no skip."""
    gaps: list[ReadinessGap] = []
    for market in markets:
        key = enable_key(dataset, market, _interval_of(dataset))
        if key not in state.enabled:
            gaps.append(
                ReadinessGap(
                    code="no_enabled_provider",
                    dataset=dataset,
                    market=market,
                    message=f"{key} 没有启用的 Provider；不会自动换源或跳过该市场",
                    remedy=(
                        f"millionaire provider enable <id> --dataset {dataset} --market {market}"
                    ),
                )
            )
    return gaps


def completeness_gaps(
    state: RegistryState,
    markets: tuple[str, ...],
    datasets: tuple[DatasetId, ...] = CORE_DATASETS,
) -> list[ReadinessGap]:
    """Report which core datasets are not covered for the markets in play."""
    gaps: list[ReadinessGap] = []
    for dataset in datasets:
        market_gaps = routing_gaps(state, dataset, markets)
        if len(market_gaps) == len(markets):
            gaps.append(
                ReadinessGap(
                    code="missing_dataset",
                    dataset=dataset,
                    message=f"{dataset} 在 {','.join(markets)} 没有启用的 Provider",
                    remedy="millionaire provider list / provider register <id>",
                )
            )
    return gaps


def check_readiness(
    *,
    required: tuple[DatasetId, ...] = CORE_DATASETS,
    assets: list[str] | tuple[str, ...] = (),
    markets: tuple[str, ...] | None = None,
    home: str | Path | None = None,
    state: RegistryState | None = None,
) -> ReadinessReport:
    """Combine routing and local-coverage checks into one report."""
    resolved_markets = markets or (markets_for_assets(assets) if assets else ("SH",))
    registry = state if state is not None else load_registry()
    gaps: list[ReadinessGap] = []
    for dataset in required:
        gaps.extend(routing_gaps(registry, dataset, resolved_markets))
        if not _local_has_data(dataset, home):
            gaps.append(
                ReadinessGap(
                    code="no_local_data",
                    dataset=dataset,
                    message=f"{dataset} 本地没有覆盖数据",
                    remedy=f"millionaire provider sync <id> --dataset {dataset}",
                )
            )
    return ReadinessReport(
        required=required, gaps=tuple(gaps), checked_markets=tuple(resolved_markets)
    )


def require_ready(report: ReadinessReport) -> None:
    """Raise a single diagnostic listing every gap, so nothing is silent."""
    if report.ready:
        return
    detail = "；".join(f"{gap.code}:{gap.dataset}" for gap in report.gaps)
    raise DatasetNotReady(f"所需数据集未就绪：{detail}")


def require_strategy_ready(
    strategy_class: type | None,
    *,
    assets: list[str] | tuple[str, ...] = (),
    markets: tuple[str, ...] | None = None,
    home: str | Path | None = None,
    state: RegistryState | None = None,
) -> ReadinessReport:
    """Fail a backtest/research run when a declared dataset is not usable.

    A strategy that declares nothing (every pre-v0.5 strategy) is not gated:
    the declaration is the opt-in, so this never retroactively blocks an
    existing strategy.  The failure carries the per-market and per-dataset
    remedies so the caller can point at ``provider enable``/``provider sync``.
    """
    required = declared_datasets(strategy_class)
    if not required:
        return ReadinessReport(required=())
    report = check_readiness(
        required=required, assets=assets, markets=markets, home=home, state=state
    )
    require_ready(report)
    return report


def empty_required_frame(dataset: DatasetId) -> pl.DataFrame:
    return pl.DataFrame(schema=dict(schema_for(dataset).columns))


def coverage_summary(home: str | Path | None = None) -> dict[str, Any]:
    """Report which datasets currently have local files (for `data status`)."""
    return {
        dataset: _local_has_data(dataset, home)
        for dataset in (*CORE_DATASETS, "bars:30m", "security_history")
    }
