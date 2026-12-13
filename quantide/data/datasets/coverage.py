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
from dataclasses import dataclass, replace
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


def _day_expr(frame: pl.DataFrame, date_column: str) -> pl.Expr:
    dtype = frame.schema.get(date_column)
    if isinstance(dtype, pl.Datetime) and dtype.time_zone:
        return pl.col(date_column).dt.convert_time_zone("Asia/Shanghai").dt.date()
    return pl.col(date_column).cast(pl.Date)


def _with_local_day(frame: pl.DataFrame, date_column: str, alias: str = "_day") -> pl.DataFrame:
    return frame.with_columns(_day_expr(frame, date_column).alias(alias))


def _read_parquet_result(path: Path, columns: tuple[str, ...]) -> tuple[pl.DataFrame | None, bool]:
    """Read requested columns from ``path`` once, returning ``(frame, is_corrupt)``."""
    if not path.is_file():
        return None, False
    try:
        names = set(pl.scan_parquet(str(path)).collect_schema().names())
        selected = [name for name in columns if name in names]
        return pl.read_parquet(path, columns=selected), False
    except Exception:
        return None, True


def _read_parquet(path: Path, columns: tuple[str, ...]) -> pl.DataFrame | None:
    frame, _ = _read_parquet_result(path, columns)
    return frame


def _read_window(
    files: list[Path],
    columns: tuple[str, ...],
    date_column: str,
    request: CoverageRequest,
) -> tuple[pl.DataFrame | None, list[Path]]:
    if not files:
        return None, []
    frames: list[pl.DataFrame] = []
    corrupt: list[Path] = []
    for path in files:
        frame, bad = _read_parquet_result(path, (date_column, "asset", *columns))
        if bad:
            corrupt.append(path)
            continue
        if frame is None or date_column not in frame.columns or "asset" not in frame.columns:
            continue
        frames.append(_with_local_day(frame, date_column))
    if not frames:
        return None, corrupt
    combined = pl.concat(frames, how="diagonal_relaxed")
    return combined.filter(pl.col("_day").is_between(request.start, request.end)), corrupt


def _corrupt_gaps(
    dataset: DatasetId, corrupt: list[Path], request: CoverageRequest, remedy: str
) -> list[ReadinessGap]:
    return [
        _gap(
            "corrupt_partition",
            dataset,
            start=request.start,
            end=request.end,
            message=f"{dataset} 分区无法解析：{path.name}",
            remedy=remedy,
        )
        for path in corrupt
    ]


def _filter_scope(frame: pl.DataFrame, request: CoverageRequest) -> pl.DataFrame:
    if request.assets:
        return frame.filter(pl.col("asset").is_in(list(request.assets)))
    if request.markets:
        suffix = pl.col("asset").str.slice(-2).str.to_uppercase()
        return frame.filter(suffix.is_in(list(request.markets)))
    return frame


def _market_from_asset(asset: str) -> str | None:
    _, _, suffix = str(asset).upper().rpartition(".")
    return suffix or None


def _checked_markets(request: CoverageRequest) -> tuple[str, ...]:
    if request.markets:
        return request.markets
    seen: list[str] = []
    for asset in request.assets:
        mkt = _market_from_asset(asset)
        if mkt and mkt not in seen:
            seen.append(mkt)
    return tuple(seen)


def _weekdays_in(start: dt.date, end: dt.date) -> list[dt.date]:
    total = (end - start).days + 1
    return [
        day
        for offset in range(max(0, total))
        if (day := start + dt.timedelta(days=offset)).weekday() < 5
    ]


def _calendar_open_days(home: Path, market: str, start: dt.date, end: dt.date) -> set[dt.date]:
    frame, bad = _read_parquet_result(
        home / LOCAL_PATHS["calendar"], ("date", "is_open", "exchange")
    )
    if bad or frame is None or "date" not in frame.columns:
        return set()
    dated = _with_local_day(frame, "date", "_cal_day").filter(
        pl.col("_cal_day").is_between(start, end)
    )
    if "is_open" in dated.columns:
        dated = dated.filter(pl.col("is_open").cast(pl.Boolean))
    if "exchange" in dated.columns:
        accepted = {exchange_for_market(market).upper(), market.upper()}
        dated = dated.filter(pl.col("exchange").str.to_uppercase().is_in(list(accepted)))
    return set(dated["_cal_day"].drop_nulls().to_list())


def _missing_weekday_coverage(
    actual_days: set[dt.date], start: dt.date, end: dt.date
) -> str | None:
    weekdays = _weekdays_in(start, end)
    if not weekdays:
        return None
    if not actual_days:
        return "窗口内没有任何交易日覆盖"
    span = (end - start).days
    if span <= 2:
        return None if (actual_days & set(weekdays)) else "窗口内缺少有效交易日"
    boundary = min(10, max(3, span // 3))
    ordered = sorted(actual_days)
    if (ordered[0] - weekdays[0]).days > boundary:
        return f"起始区间缺少覆盖（最早 {ordered[0]} 晚于 {weekdays[0]}）"
    if (weekdays[-1] - ordered[-1]).days > boundary:
        return f"末尾区间缺少覆盖（最晚 {ordered[-1]} 早于 {weekdays[-1]}）"
    for prev_day, next_day in zip(ordered, ordered[1:], strict=False):
        if (next_day - prev_day).days > 14:
            return f"窗口内存在超过 14 天的交易日断档（{prev_day}~{next_day}）"
    density = len(actual_days & set(weekdays)) / len(weekdays)
    if density < 0.65:
        return f"交易日覆盖密度不足（{len(actual_days & set(weekdays))}/{len(weekdays)}）"
    return None


def _market_start(request: CoverageRequest, market: str) -> dt.date:
    """Exclude pre-listing sessions from a whole-market replay.

    Never infer inception from the first downloaded bar: that would hide real
    missing history. Keep explicit assets and incomplete masters fail-closed.
    """
    if request.assets:
        return request.start
    master = _read_parquet(request.home / LOCAL_PATHS["security_list"], ("asset", "list_date"))
    if master is None or not {"asset", "list_date"}.issubset(master.columns):
        return request.start
    if master.schema["list_date"] != pl.Date or master.schema["asset"] != pl.String:
        return request.start
    dates = master.filter(pl.col("asset").str.to_uppercase().str.ends_with(f".{market}"))[
        "list_date"
    ]
    if dates.is_empty() or dates.null_count():
        return request.start
    first = dates.min()
    return max(request.start, first) if isinstance(first, dt.date) else request.start


def _market_day_reason(
    market: str, actual_days: set[dt.date], request: CoverageRequest
) -> str | None:
    start = _market_start(request, market)
    if start > request.end:
        return None
    if start > request.start:
        request = replace(request, start=start)
        actual_days = {day for day in actual_days if day >= start}
    expected_open = _calendar_open_days(request.home, market, request.start, request.end)
    if expected_open:
        missing = sorted(expected_open - actual_days)
        if not missing:
            return None
        sample = ", ".join(day.isoformat() for day in missing[:3])
        suffix = " 等" if len(missing) > 3 else ""
        return f"按日历缺少 {len(missing)} 个交易日（{sample}{suffix}）"
    return _missing_weekday_coverage(actual_days, request.start, request.end)


def _trading_day_gaps(
    request: CoverageRequest,
    frame: pl.DataFrame,
    *,
    present_markets: set[str],
    detail: str,
    remedy: str,
) -> list[ReadinessGap]:
    if "_day" not in frame.columns or "asset" not in frame.columns:
        return []
    gaps: list[ReadinessGap] = []
    with_mkt = frame.with_columns(pl.col("asset").str.slice(-2).str.to_uppercase().alias("_mkt"))
    for market in _checked_markets(request):
        if market not in present_markets:
            continue
        actual_days = set(with_mkt.filter(pl.col("_mkt") == market)["_day"].drop_nulls().to_list())
        problem = _market_day_reason(market, actual_days, request)
        if problem:
            gaps.append(
                _gap(
                    "missing_window",
                    request.dataset,
                    market=market,
                    start=request.start,
                    end=request.end,
                    message=(
                        f"{request.dataset} 在 {request.start}~{request.end} 的 {market} 市场"
                        f"{detail}不完整：{problem}"
                    ),
                    remedy=remedy,
                )
            )
    return gaps


def _missing_gaps(
    request: CoverageRequest,
    frame: pl.DataFrame | None,
    *,
    detail: str,
    remedy: str,
    check_trading_days: bool = False,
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
    gaps: list[ReadinessGap] = []
    if request.assets:
        gaps.extend(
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
        )
    present_markets = {mkt for asset in available if (mkt := _market_from_asset(asset)) is not None}
    for market in request.markets:
        if market not in present_markets and _market_start(request, market) > request.end:
            continue
        if market not in present_markets:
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
    if check_trading_days and not (request.assets and gaps):
        gaps.extend(
            _trading_day_gaps(
                request,
                frame,
                present_markets=present_markets,
                detail=detail,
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
    frame, corrupt = _read_window(files, ("close",), "date", request)
    corrupt_gaps = _corrupt_gaps(dataset, corrupt, request, remedy)
    if corrupt_gaps and frame is None:
        return corrupt_gaps
    gaps = _missing_gaps(
        request,
        frame,
        detail="日线" if dataset == "bars:1d" else "30 分钟",
        remedy=remedy,
        check_trading_days=True,
    )
    return [*gaps, *corrupt_gaps]


def _minute_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    return _bars_gaps(request, "bars:30m")


def _calendar_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    path = request.home / LOCAL_PATHS["calendar"]
    frame, bad = _read_parquet_result(path, ("date", "is_open", "exchange"))
    remedy = _sync_remedy("calendar", request)
    if bad:
        return _corrupt_gaps("calendar", [path], request, remedy)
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
    if "date" not in frame.columns:
        return _corrupt_gaps("calendar", [path], request, remedy)
    frame = _with_local_day(frame, "date", "date").filter(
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
    open_frame = (
        frame.filter(pl.col("is_open").cast(pl.Boolean)) if "is_open" in frame.columns else frame
    )
    if open_frame.is_empty():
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
    if "exchange" not in open_frame.columns or not request.markets:
        problem = _missing_weekday_coverage(
            set(open_frame["date"].drop_nulls().to_list()), request.start, request.end
        )
        return (
            [
                _gap(
                    "missing_window",
                    "calendar",
                    start=request.start,
                    end=request.end,
                    message=f"calendar 在 {request.start}~{request.end} 覆盖不完整：{problem}",
                    remedy=remedy,
                )
            ]
            if problem
            else []
        )
    exchanges = {
        str(value).upper() for value in open_frame["exchange"].drop_nulls().unique().to_list()
    }
    gaps: list[ReadinessGap] = []
    for market in request.markets:
        accepted = {exchange_for_market(market).upper(), market.upper()}
        if not (accepted & exchanges):
            gaps.append(
                _gap(
                    "missing_market",
                    "calendar",
                    market=market,
                    start=request.start,
                    end=request.end,
                    message=f"calendar 在 {request.start}~{request.end} 没有 {market} 市场日历",
                    remedy=remedy,
                )
            )
            continue
        mkt_days = set(
            open_frame.filter(pl.col("exchange").str.to_uppercase().is_in(list(accepted)))["date"]
            .drop_nulls()
            .to_list()
        )
        problem = _missing_weekday_coverage(mkt_days, request.start, request.end)
        if problem:
            gaps.append(
                _gap(
                    "missing_window",
                    "calendar",
                    market=market,
                    start=request.start,
                    end=request.end,
                    message=(
                        f"calendar 在 {request.start}~{request.end} 的 {market} "
                        f"覆盖不完整：{problem}"
                    ),
                    remedy=remedy,
                )
            )
    return gaps


def _security_list_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    path = request.home / LOCAL_PATHS["security_list"]
    frame, bad = _read_parquet_result(path, ("asset",))
    remedy = _sync_remedy("security_list", request)
    if bad:
        return _corrupt_gaps("security_list", [path], request, remedy)
    if frame is None or frame.is_empty():
        return [
            _gap(
                "no_local_data",
                "security_list",
                message="security_list 本地没有证券主数据",
                remedy=remedy,
            )
        ]
    if "asset" not in frame.columns:
        return _corrupt_gaps("security_list", [path], request, remedy)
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


def _read_aux_path(
    path: Path, dataset: DatasetId, request: CoverageRequest
) -> tuple[pl.DataFrame | None, list[Path]]:
    values, _ = DAILY_AUX_COLUMNS[dataset]
    aliases = {"adj_factor": ("adjust", "adj_factor")}.get(dataset, values)
    if path.is_dir():
        files = _window_files(path, request.start, request.end)
        return _read_window(files, (*aliases, "status"), "date", request)
    frame, bad = _read_parquet_result(path, ("date", "asset", *aliases, "status"))
    if bad:
        return None, [path]
    if frame is None:
        return None, []
    if "date" not in frame.columns or "asset" not in frame.columns:
        return None, [path]
    return (
        _with_local_day(frame, "date").filter(
            pl.col("_day").is_between(request.start, request.end)
        ),
        [],
    )


def _aux_frames(
    request: CoverageRequest, dataset: DatasetId
) -> tuple[pl.DataFrame | None, tuple[str, ...], list[Path]]:
    values, status = DAILY_AUX_COLUMNS[dataset]
    frames: list[pl.DataFrame] = []
    corrupt: list[Path] = []
    daily_files = _window_files(request.home / LOCAL_PATHS["bars:1d"], request.start, request.end)
    daily, daily_bad = _read_window(daily_files, (*values, status), "date", request)
    corrupt.extend(daily_bad)
    if daily is not None:
        frames.append(daily)
    sources: tuple[str, ...] = ("daily",) if daily is not None else ()
    for relative in (LOCAL_PATHS[dataset], *EXTRA_LOCAL_PATHS.get(dataset, ())):
        frame, aux_bad = _read_aux_path(request.home / relative, dataset, request)
        corrupt.extend(aux_bad)
        if frame is not None and not frame.is_empty():
            frames.append(frame)
            sources += (relative,)
    if not frames:
        return None, sources, corrupt
    return pl.concat(frames, how="diagonal_relaxed"), sources, corrupt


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
    frame, sources, corrupt = _aux_frames(request, dataset)
    remedy = _sync_remedy(dataset, request)
    corrupt_gaps = _corrupt_gaps(dataset, corrupt, request, remedy)
    valid = _aux_valid(frame, dataset) if frame is not None else None
    if corrupt_gaps and (valid is None or valid.is_empty()):
        return corrupt_gaps
    detail = "融合日线/aux " if sources else ""
    gaps = _missing_gaps(
        request,
        valid,
        detail=detail or "辅助",
        remedy=remedy,
        check_trading_days=True,
    )
    return [*gaps, *corrupt_gaps]


def _security_history_gaps(request: CoverageRequest) -> list[ReadinessGap]:
    root = request.home / LOCAL_PATHS["security_history"]
    # R-17: do not prune by partition date.  A record with ``valid_from`` before
    # the window and ``valid_to`` null is still valid, but its partition is named
    # by ``valid_from`` and would be dropped before the row filter can keep it.
    files = _all_parquet_files(root)
    remedy = _sync_remedy("security_history", request)
    frames: list[pl.DataFrame] = []
    corrupt: list[Path] = []
    for path in files:
        frame, bad = _read_parquet_result(path, ("asset", "valid_from", "valid_to"))
        if bad:
            corrupt.append(path)
            continue
        if frame is not None:
            if "valid_from" not in frame.columns or "asset" not in frame.columns:
                corrupt.append(path)
                continue
            frames.append(frame)
    corrupt_gaps = _corrupt_gaps("security_history", corrupt, request, remedy)
    if not frames:
        if corrupt_gaps:
            return corrupt_gaps
        return [
            _gap(
                "no_local_data",
                "security_history",
                message="security_history 本地没有历史证券变更数据",
                remedy=remedy,
            )
        ]
    frame = _filter_scope(pl.concat(frames, how="diagonal_relaxed"), request)
    valid_from = pl.col("valid_from").cast(pl.Date)
    valid_to = pl.col("valid_to").cast(pl.Date) if "valid_to" in frame.columns else pl.lit(None)
    frame = frame.filter(
        (valid_from <= request.end) & (valid_to.is_null() | (valid_to >= request.start))
    )
    gaps = _missing_gaps(request, frame, detail="历史证券", remedy=remedy)
    return [*gaps, *corrupt_gaps]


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
    frame, _ = _read_window(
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
