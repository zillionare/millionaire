"""Local dataset coverage: does the store cover this asset/market/window?

Readiness has two halves.  :mod:`quantide.data.datasets.readiness` decides
whether a source is allowed to serve a dataset for a market; this module reads
the local files and answers whether the requested window, market and assets are
actually covered.  A non-empty directory is never enough: rows must fall inside
the window and belong to the requested scope.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

from quantide.data.datasets.schema import (
    CORE_DATASETS,
    DatasetId,
    exchange_for_market,
    normalize_market,
)
from quantide.data.datasets.store import AUX_DATASETS, DAILY_AUX_COLUMNS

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

#: Additional real read paths used by the production readers.
EXTRA_LOCAL_PATHS: dict[DatasetId, tuple[str, ...]] = {
    "st_status": ("data/stock_status_pit.parquet",),
    "limit_price": ("data/aux/limit_price",),
    "adj_factor": ("data/adj_factor.parquet",),
}

_VALID_AUX_STATUS = frozenset({"ok", "not_applicable"})


@dataclass(frozen=True)
class CoverageRequest:
    """One dataset's coverage question for a resolved run scope."""

    dataset: DatasetId
    home: Path
    assets: tuple[str, ...]
    markets: tuple[str, ...]
    start: dt.date
    end: dt.date


@dataclass(frozen=True)
class ReadinessGap:
    """One reason a run cannot start, with the command that fixes it."""

    code: str
    dataset: DatasetId
    market: str | None = None
    asset: str | None = None
    start: dt.date | None = None
    end: dt.date | None = None
    message: str = ""
    remedy: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "dataset": self.dataset,
            "market": self.market,
            "asset": self.asset,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "message": self.message,
            "remedy": self.remedy,
        }


def resolve_data_home(home: str | Path | None = None) -> Path:
    if home is not None:
        return Path(home)
    from quantide.config.settings import get_data_home

    return Path(get_data_home())


def _gap(
    code: str,
    dataset: DatasetId,
    *,
    market: str | None = None,
    asset: str | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
    message: str = "",
    remedy: str = "",
) -> ReadinessGap:
    return ReadinessGap(
        code=code,
        dataset=dataset,
        market=market,
        asset=asset,
        start=start,
        end=end,
        message=message,
        remedy=remedy,
    )


def _exists(root: Path, dataset: DatasetId) -> bool:
    target = root / LOCAL_PATHS[dataset]
    if target.suffix == ".parquet":
        return target.exists() and target.stat().st_size > 0
    return target.is_dir() and any(target.rglob("*.parquet"))


def _has_parquet(target: Path) -> bool:
    if target.suffix == ".parquet":
        return target.exists() and target.stat().st_size > 0
    return target.is_dir() and any(target.rglob("*.parquet"))


def _daily_has_columns(home: Path, columns: tuple[str, ...], date_column: str = "date") -> bool:
    root = home / LOCAL_PATHS["bars:1d"]
    files = sorted(root.rglob("*.parquet")) if root.is_dir() else []
    if not files:
        return False
    try:
        names = set(pl.scan_parquet(str(files[0])).collect_schema().names())
    except Exception:
        return False
    return date_column in names and "asset" in names and any(name in names for name in columns)


def local_has_data(
    dataset: DatasetId,
    home: str | Path | None = None,
    *,
    assets: tuple[str, ...] = (),
    markets: tuple[str, ...] = (),
    start: dt.date | None = None,
    end: dt.date | None = None,
) -> bool:
    """Return whether the local store covers the requested dataset scope.

    Without a window this only answers "is there any local file/column".  A
    run always supplies ``start``/``end`` so directory existence alone can
    never satisfy the check.
    """
    if start is not None or end is not None:
        if start is None or end is None:
            return False
        return not local_coverage_gaps(
            dataset, assets=assets, markets=markets, start=start, end=end, home=home
        )
    root = resolve_data_home(home)
    if dataset in AUX_DATASETS and dataset in DAILY_AUX_COLUMNS:
        candidates = (LOCAL_PATHS[dataset], *EXTRA_LOCAL_PATHS.get(dataset, ()))
        if any(_has_parquet(root / path) for path in candidates):
            return True
        values, status = DAILY_AUX_COLUMNS[dataset]
        return _daily_has_columns(root, (*values, status))
    return _exists(root, dataset)


def _partition_value(name: str) -> tuple[str, str] | None:
    key, separator, value = name.partition("=")
    return (key, value) if separator and key.startswith("partition_key_") else None


def _partition_span(parts: list[str]) -> dict[str, str]:
    span: dict[str, str] = {}
    for part in parts:
        parsed = _partition_value(part)
        if parsed is not None:
            span[parsed[0]] = parsed[1]
    return span


def _partition_in_window(parts: list[str], start: dt.date, end: dt.date) -> bool:
    span = _partition_span(parts)
    try:
        year = int(span["partition_key_year"]) if "partition_key_year" in span else None
        month = int(span["partition_key_month"]) if "partition_key_month" in span else None
        day = (
            dt.date.fromisoformat(span["partition_key_day"])
            if "partition_key_day" in span
            else None
        )
    except ValueError:
        return True
    if year is not None and not start.year <= year <= end.year:
        return False
    if year is not None and month is not None and not _month_in_window(year, month, start, end):
        return False
    return day is None or start <= day <= end


def _month_in_window(year: int, month: int, start: dt.date, end: dt.date) -> bool:
    return (start.year, start.month) <= (year, month) <= (end.year, end.month)


def _file_overlaps(path: Path, root: Path, start: dt.date, end: dt.date) -> bool:
    try:
        parts = list(path.relative_to(root).parts[:-1])
    except ValueError:
        return True
    return _partition_in_window(parts, start, end)


def _window_files(root: Path, start: dt.date, end: dt.date) -> list[Path]:
    if root.is_file():
        return [root] if root.suffix == ".parquet" else []
    if not root.is_dir():
        return []
    return [
        path for path in sorted(root.rglob("*.parquet")) if _file_overlaps(path, root, start, end)
    ]


def _read_parquet(path: Path, columns: tuple[str, ...]) -> pl.DataFrame | None:
    if not path.is_file():
        return None
    try:
        names = set(pl.scan_parquet(str(path)).collect_schema().names())
        selected = [name for name in columns if name in names]
        return pl.read_parquet(path, columns=selected)
    except Exception:
        return None


def _unreadable_partitions(files: list[Path], columns: tuple[str, ...]) -> list[Path]:
    """Partitions that exist but cannot be parsed (R-12: a gap, not silence)."""
    broken: list[Path] = []
    for path in files:
        if not path.is_file():
            continue
        try:
            names = set(pl.scan_parquet(str(path)).collect_schema().names())
            selected = [name for name in columns if name in names]
            pl.read_parquet(path, columns=selected)
        except Exception:
            broken.append(path)
    return broken


def _read_window(
    files: list[Path],
    columns: tuple[str, ...],
    date_column: str,
    request: CoverageRequest,
) -> pl.DataFrame | None:
    if not files:
        return None
    frames: list[pl.DataFrame] = []
    for path in files:
        frame = _read_parquet(path, (date_column, "asset", *columns))
        if frame is None or date_column not in frame.columns or "asset" not in frame.columns:
            continue
        frames.append(frame)
    if not frames:
        return None
    frame = pl.concat(frames, how="diagonal_relaxed")
    return frame.with_columns(pl.col(date_column).cast(pl.Date).alias("_day")).filter(
        pl.col("_day").is_between(request.start, request.end)
    )


def _filter_scope(frame: pl.DataFrame, request: CoverageRequest) -> pl.DataFrame:
    if request.assets:
        return frame.filter(pl.col("asset").is_in(list(request.assets)))
    if request.markets:
        suffix = pl.col("asset").str.slice(-2).str.to_uppercase()
        return frame.filter(suffix.is_in(list(request.markets)))
    return frame


def _missing_gaps(
    request: CoverageRequest,
    frame: pl.DataFrame | None,
    *,
    detail: str,
    remedy: str,
) -> list[ReadinessGap]:
    if frame is None:
        return [
            _gap(
                "no_local_data",
                request.dataset,
                start=request.start,
                end=request.end,
                message=f"{request.dataset} 本地没有任何 {detail}数据",
                remedy=remedy,
            )
        ]
    if frame.is_empty():
        return [
            _gap(
                "missing_window",
                request.dataset,
                start=request.start,
                end=request.end,
                message=(
                    f"{request.dataset} 本地有 {detail}数据，但 {request.start}~{request.end} "
                    "窗口内没有覆盖行"
                ),
                remedy=remedy,
            )
        ]
    available = {str(asset).upper() for asset in frame["asset"].unique().to_list()}
    if request.assets:
        return [
            _gap(
                "missing_asset",
                request.dataset,
                asset=asset,
                start=request.start,
                end=request.end,
                message=(
                    f"{request.dataset} 在 {request.start}~{request.end} 没有 {asset} "
                    f"的{detail}数据"
                ),
                remedy=remedy,
            )
            for asset in request.assets
            if asset.upper() not in available
        ]
    gaps: list[ReadinessGap] = []
    for market in request.markets:
        if not any(asset.endswith(f".{market}") for asset in available):
            gaps.append(
                _gap(
                    "missing_market",
                    request.dataset,
                    market=market,
                    start=request.start,
                    end=request.end,
                    message=(
                        f"{request.dataset} 在 {request.start}~{request.end} 没有 {market} "
                        f"市场的{detail}数据"
                    ),
                    remedy=remedy,
                )
            )
    return gaps


def _sync_remedy(dataset: DatasetId, request: CoverageRequest) -> str:
    return (
        f"在数据初始化/同步中补齐 {dataset} 的 {request.start}~{request.end} 覆盖，"
        f"或启用 Provider 后运行 millionaire provider sync <id> --dataset {dataset} "
        f"--start {request.start} --end {request.end}"
    )


def _bars_gaps(request: CoverageRequest, dataset: DatasetId = "bars:1d") -> list[ReadinessGap]:
    root = request.home / LOCAL_PATHS[dataset]
    files = _window_files(root, request.start, request.end)
    remedy = _sync_remedy(dataset, request)
    if not files and root.exists() and any(root.rglob("*.parquet")):
        return [
            _gap(
                "missing_window",
                dataset,
                start=request.start,
                end=request.end,
                message=(
                    f"{dataset} 本地有数据，但 {request.start}~{request.end} 窗口内没有任何分区覆盖"
                ),
                remedy=remedy,
            )
        ]
    frame = _read_window(files, ("close",), "date", request)
    gaps = _missing_gaps(
        request,
        frame,
        detail="日线" if dataset == "bars:1d" else "30 分钟",
        remedy=remedy,
    )
    # R-12: a partition that exists but cannot be parsed is a gap, not silence.
    for path in _unreadable_partitions(files, ("date", "asset", "close")):
        gaps.append(
            _gap(
                "corrupt_partition",
                dataset,
                start=request.start,
                end=request.end,
                message=f"{dataset} 分区无法解析：{path.name}",
                remedy=remedy,
            )
        )
    return gaps


def _minute_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    return _bars_gaps(request, "bars:30m")


def _calendar_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    path = request.home / LOCAL_PATHS["calendar"]
    frame = _read_parquet(path, ("date", "is_open", "exchange"))
    remedy = _sync_remedy("calendar", request)
    if frame is None:
        return [
            _gap(
                "no_local_data",
                "calendar",
                start=request.start,
                end=request.end,
                message="calendar 本地没有交易日历文件",
                remedy=remedy,
            )
        ]
    frame = frame.with_columns(pl.col("date").cast(pl.Date)).filter(
        pl.col("date").is_between(request.start, request.end)
    )
    if frame.is_empty():
        return [
            _gap(
                "missing_window",
                "calendar",
                start=request.start,
                end=request.end,
                message=f"calendar 没有覆盖 {request.start}~{request.end} 的交易日",
                remedy=remedy,
            )
        ]
    if "is_open" in frame.columns and not bool(frame["is_open"].cast(pl.Boolean).any()):
        return [
            _gap(
                "missing_window",
                "calendar",
                start=request.start,
                end=request.end,
                message=f"calendar 在 {request.start}~{request.end} 没有开市日",
                remedy=remedy,
            )
        ]
    if "exchange" not in frame.columns or not request.markets:
        return []
    exchanges = {str(value).upper() for value in frame["exchange"].drop_nulls().unique().to_list()}
    return [
        _gap(
            "missing_market",
            "calendar",
            market=market,
            start=request.start,
            end=request.end,
            message=f"calendar 在 {request.start}~{request.end} 没有 {market} 市场日历",
            remedy=remedy,
        )
        for market in request.markets
        if exchange_for_market(market) not in exchanges and market not in exchanges
    ]


def _security_list_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    path = request.home / LOCAL_PATHS["security_list"]
    frame = _read_parquet(path, ("asset",))
    remedy = _sync_remedy("security_list", request)
    if frame is None or frame.is_empty():
        return [
            _gap(
                "no_local_data",
                "security_list",
                message="security_list 本地没有证券主数据",
                remedy=remedy,
            )
        ]
    if request.assets:
        available = {str(asset).upper() for asset in frame["asset"].unique().to_list()}
        return [
            _gap(
                "missing_asset",
                "security_list",
                asset=asset,
                message=f"security_list 未登记 {asset}",
                remedy=remedy,
            )
            for asset in request.assets
            if asset.upper() not in available
        ]
    if request.markets:
        suffixes = {str(asset).upper().rsplit(".", 1)[-1] for asset in frame["asset"].to_list()}
        return [
            _gap(
                "missing_market",
                "security_list",
                market=market,
                message=f"security_list 未登记 {market} 市场证券",
                remedy=remedy,
            )
            for market in request.markets
            if market not in suffixes
        ]
    return []


def _read_aux_path(path: Path, dataset: DatasetId, request: CoverageRequest) -> pl.DataFrame | None:
    values, _ = DAILY_AUX_COLUMNS[dataset]
    aliases = {"adj_factor": ("adjust", "adj_factor")}.get(dataset, values)
    if path.is_dir():
        files = _window_files(path, request.start, request.end)
        return _read_window(files, (*aliases, "status"), "date", request)
    frame = _read_parquet(path, ("date", "asset", *aliases, "status"))
    if frame is None or "date" not in frame.columns or "asset" not in frame.columns:
        return None
    return frame.with_columns(pl.col("date").cast(pl.Date).alias("_day")).filter(
        pl.col("_day").is_between(request.start, request.end)
    )


def _aux_frames(
    request: CoverageRequest, dataset: DatasetId
) -> tuple[pl.DataFrame | None, tuple[str, ...]]:
    values, status = DAILY_AUX_COLUMNS[dataset]
    frames: list[pl.DataFrame] = []
    daily_files = _window_files(request.home / LOCAL_PATHS["bars:1d"], request.start, request.end)
    daily = _read_window(daily_files, (*values, status), "date", request)
    if daily is not None:
        frames.append(daily)
    sources: tuple[str, ...] = ("daily",) if daily is not None else ()
    for relative in (LOCAL_PATHS[dataset], *EXTRA_LOCAL_PATHS.get(dataset, ())):
        frame = _read_aux_path(request.home / relative, dataset, request)
        if frame is not None and not frame.is_empty():
            frames.append(frame)
            sources += (relative,)
    if not frames:
        return None, sources
    return pl.concat(frames, how="diagonal_relaxed"), sources


def _aux_valid(frame: pl.DataFrame, dataset: DatasetId) -> pl.DataFrame:
    values, status = DAILY_AUX_COLUMNS[dataset]
    aliases = {"adj_factor": ("adjust", "adj_factor")}.get(dataset, values)
    present = [name for name in aliases if name in frame.columns]
    if not present and status not in frame.columns:
        return frame.clear()
    has_value = (
        pl.any_horizontal([pl.col(name).is_not_null() for name in present])
        if present
        else pl.lit(False)
    )
    has_status = pl.lit(False)
    for column in (status, "status"):
        if column in frame.columns:
            has_status = has_status | (pl.col(column) == "not_applicable")
    return frame.filter(has_value | has_status)


def _aux_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    dataset = request.dataset
    frame, sources = _aux_frames(request, dataset)
    valid = _aux_valid(frame, dataset) if frame is not None else None
    detail = "融合日线/aux " if sources else ""
    return _missing_gaps(
        request,
        valid,
        detail=detail or "辅助",
        remedy=_sync_remedy(dataset, request),
    )


def _security_history_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    root = request.home / LOCAL_PATHS["security_history"]
    # R-17: do not prune by partition date.  A record with ``valid_from`` before
    # the window and ``valid_to`` null is still valid, but its partition is named
    # by ``valid_from`` and would be dropped before the row filter can keep it.
    files = _all_parquet_files(root)
    frames = []
    for path in files:
        frame = _read_parquet(path, ("asset", "valid_from", "valid_to"))
        if frame is not None and "valid_from" in frame.columns:
            frames.append(frame)
    if not frames:
        return [
            _gap(
                "no_local_data",
                "security_history",
                message="security_history 本地没有历史证券变更数据",
                remedy=_sync_remedy("security_history", request),
            )
        ]
    frame = _filter_scope(pl.concat(frames, how="diagonal_relaxed"), request)
    valid_from = pl.col("valid_from").cast(pl.Date)
    valid_to = pl.col("valid_to").cast(pl.Date) if "valid_to" in frame.columns else pl.lit(None)
    frame = frame.filter(
        (valid_from <= request.end) & (valid_to.is_null() | (valid_to >= request.start))
    )
    return _missing_gaps(
        request, frame, detail="历史证券", remedy=_sync_remedy("security_history", request)
    )


def _all_parquet_files(root: Path) -> list[Path]:
    """Every parquet under ``root`` regardless of its partition date (R-17)."""
    if not root.exists():
        return []
    return sorted(root.rglob("*.parquet"))


_HANDLERS: dict[DatasetId, Callable[[CoverageRequest], list[ReadinessGap]]] = {
    "calendar": _calendar_gaps,
    "security_list": _security_list_gaps,
    "bars:1d": _bars_gaps,
    "bars:30m": _minute_gaps,
    "st_status": _aux_gaps,
    "limit_price": _aux_gaps,
    "adj_factor": _aux_gaps,
    "security_history": _security_history_gaps,
}


def local_coverage_gaps(
    dataset: DatasetId,
    *,
    assets: tuple[str, ...] = (),
    markets: tuple[str, ...] = (),
    start: dt.date | None = None,
    end: dt.date | None = None,
    home: str | Path | None = None,
) -> list[ReadinessGap]:
    """Check local coverage for one dataset, market/asset and window."""
    root = resolve_data_home(home)
    if start is None or end is None:
        if local_has_data(dataset, root):
            return []
        return [
            _gap(
                "no_local_data",
                dataset,
                message=f"{dataset} 本地没有覆盖数据",
                remedy=f"millionaire provider sync <id> --dataset {dataset}",
            )
        ]
    request = CoverageRequest(
        dataset=dataset,
        home=root,
        assets=tuple(dict.fromkeys(str(asset).upper() for asset in assets if str(asset).strip())),
        markets=tuple(normalize_market(market) for market in markets),
        start=start,
        end=end,
    )
    return _HANDLERS[dataset](request)


def active_markets(
    home: str | Path | None = None,
    *,
    start: dt.date | None = None,
    end: dt.date | None = None,
) -> tuple[str, ...]:
    """Return the markets the local daily store actually covers in the window."""
    root = resolve_data_home(home)
    if start is None or end is None:
        return ()
    request = CoverageRequest("bars:1d", root, (), (), start, end)
    frame = _read_window(
        _window_files(root / LOCAL_PATHS["bars:1d"], start, end), ("close",), "date", request
    )
    if frame is None or frame.is_empty():
        return ()
    return tuple(
        sorted({str(asset).upper().rsplit(".", 1)[-1] for asset in frame["asset"].to_list()})
    )


def security_list_markets(home: str | Path | None = None) -> tuple[str, ...]:
    """Return the markets the authoritative security master lists.

    A whole-market universe is defined by the security master, not by whichever
    market happens to have bars locally; otherwise a store with only SH rows
    would silently shrink "the whole market" to SH.
    """
    root = resolve_data_home(home)
    frame = _read_parquet(root / LOCAL_PATHS["security_list"], ("asset",))
    if frame is None or frame.is_empty():
        return ()
    return tuple(
        sorted({str(asset).upper().rsplit(".", 1)[-1] for asset in frame["asset"].to_list()})
    )


def coverage_summary(home: str | Path | None = None) -> dict[str, bool]:
    """Report which datasets currently have local files (for `data status`)."""
    return {
        dataset: local_has_data(dataset, home)
        for dataset in (*CORE_DATASETS, "bars:30m", "security_history")
    }


__all__ = [
    "EXTRA_LOCAL_PATHS",
    "LOCAL_PATHS",
    "CoverageRequest",
    "ReadinessGap",
    "active_markets",
    "coverage_summary",
    "local_coverage_gaps",
    "local_has_data",
    "resolve_data_home",
    "security_list_markets",
]
