"""Historical data coverage contracts for backtests and maintenance."""

from __future__ import annotations

import datetime
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import polars as pl
from loguru import logger

from quantide.config.settings import get_epoch
from quantide.core.enums import FrameType


class DataCoverageError(RuntimeError):
    """A requested backtest range cannot be served by the local data contract."""

    def __init__(
        self, message: str, report: CoverageReport | MinuteCoverageReport | None = None
    ) -> None:
        super().__init__(message)
        self.report = report


@dataclass(frozen=True)
class CoverageGap:
    """One contiguous run of missing trading sessions for a dataset."""

    dataset: str
    sessions: tuple[datetime.date, ...]
    blocking: bool = True

    @property
    def start(self) -> datetime.date:
        return self.sessions[0]

    @property
    def end(self) -> datetime.date:
        return self.sessions[-1]

    @property
    def count(self) -> int:
        return len(self.sessions)


@dataclass(frozen=True)
class CoverageReport:
    """Coverage result for one requested interval."""

    start: datetime.date
    end: datetime.date
    epoch: datetime.date
    gaps: tuple[CoverageGap, ...]
    warnings: tuple[str, ...] = ()

    @property
    def blocking_gaps(self) -> tuple[CoverageGap, ...]:
        return tuple(gap for gap in self.gaps if gap.blocking)

    @property
    def ok(self) -> bool:
        return not self.blocking_gaps

    def message(self) -> str:
        blocking = self.blocking_gaps
        if not blocking:
            return ""
        parts = [
            f"{gap.dataset} 缺少 {gap.start}~{gap.end}（{gap.count} 个交易日）" for gap in blocking
        ]
        return "回测区间数据不完整：" + "；".join(parts)


def normalize_session(value: datetime.date | datetime.datetime) -> datetime.date:
    """Normalize calendar frames to a plain date."""
    return value.date() if isinstance(value, datetime.datetime) else value


def _calendar_api(calendar_obj: Any | None) -> Any:
    if calendar_obj is not None:
        return calendar_obj
    from quantide.data.models.calendar import calendar

    return calendar


def expected_sessions(
    start: datetime.date,
    end: datetime.date,
    *,
    calendar_obj: Any | None = None,
) -> tuple[datetime.date, ...]:
    """Return calendar sessions in ``[start, end]`` without surrounding carry-in."""
    if start > end:
        return ()
    frames = _calendar_api(calendar_obj).get_frames(start, end, FrameType.DAY)
    return tuple(day for frame in frames if start <= (day := normalize_session(frame)) <= end)


def missing_session_groups(
    expected: Iterable[datetime.date],
    available: Iterable[datetime.date],
) -> tuple[tuple[datetime.date, ...], ...]:
    """Group consecutive missing sessions in trading-session order."""
    present = set(available)
    groups: list[tuple[datetime.date, ...]] = []
    current: list[datetime.date] = []
    for session in expected:
        if session in present:
            if current:
                groups.append(tuple(current))
                current = []
            continue
        current.append(session)
    if current:
        groups.append(tuple(current))
    return tuple(groups)


def _daily_basic_dates() -> set[datetime.date]:
    from quantide.data.models.daily_basic import daily_basic

    if not getattr(daily_basic, "_loaded", False):
        daily_basic.load()
    if daily_basic.data.is_empty():
        return set()
    return set(daily_basic.data["date"].to_list())


def _index_dates(
    index_code: str | None,
    start: datetime.date,
    end: datetime.date,
) -> set[datetime.date]:
    from quantide.data import get_index_bars_store

    store = get_index_bars_store()
    codes = [index_code] if index_code else None
    frame: pl.DataFrame | pl.LazyFrame | None = store.get(codes, start, end)
    if frame is None:
        return set()
    if isinstance(frame, pl.LazyFrame):
        frame = frame.collect()
    if frame.is_empty():
        return set()
    return set(frame["date"].to_list())


def _limit_dates() -> set[datetime.date]:
    from quantide.data import get_limit_price_store

    return set(get_limit_price_store().available_dates)


def dataset_available_dates(
    dataset: str,
    start: datetime.date,
    end: datetime.date,
    *,
    index_code: str | None = None,
) -> set[datetime.date]:
    """Read the set of locally available sessions for a required dataset."""
    if dataset == "daily_bars":
        from quantide.data.models.daily_bars import daily_bars

        return {day for day in daily_bars.available_dates if start <= day <= end}
    if dataset == "daily_basic":
        return {day for day in _daily_basic_dates() if start <= day <= end}
    if dataset == "limit_price":
        return {day for day in _limit_dates() if start <= day <= end}
    if dataset == "index_bars":
        return _index_dates(index_code, start, end)
    raise ValueError(f"unknown coverage dataset: {dataset}")


def _gaps_for_dataset(
    dataset: str,
    sessions: Sequence[datetime.date],
    start: datetime.date,
    end: datetime.date,
    *,
    blocking: bool,
    index_code: str | None = None,
) -> list[CoverageGap]:
    available = dataset_available_dates(dataset, start, end, index_code=index_code)
    return [
        CoverageGap(dataset, group, blocking)
        for group in missing_session_groups(sessions, available)
    ]


def _optional_gaps(
    optional: Sequence[tuple[str, str | None]],
    sessions: Sequence[datetime.date],
    start: datetime.date,
    end: datetime.date,
) -> tuple[list[CoverageGap], list[str]]:
    gaps: list[CoverageGap] = []
    warnings: list[str] = []
    for dataset, index_code in optional:
        try:
            gaps.extend(
                _gaps_for_dataset(
                    dataset,
                    sessions,
                    start,
                    end,
                    blocking=False,
                    index_code=index_code,
                )
            )
        except Exception as exc:
            warnings.append(f"{dataset} 不可用：{exc}")
    return gaps, warnings


def build_coverage_report(
    start: datetime.date,
    end: datetime.date,
    *,
    required: Sequence[str] = ("daily_bars",),
    optional: Sequence[tuple[str, str | None]] = (),
    epoch: datetime.date | None = None,
    calendar_obj: Any | None = None,
) -> CoverageReport:
    """Build a coverage report over the requested backtest interval."""
    epoch = epoch or get_epoch()
    if start < epoch:
        raise DataCoverageError(f"回测起点 {start} 早于数据起点 epoch={epoch}")
    if calendar_obj is None:
        from quantide.data.models.calendar import calendar as calendar_obj
    calendar_end = getattr(calendar_obj, "end", None)
    if isinstance(calendar_end, datetime.date) and end > calendar_end:
        raise DataCoverageError(f"交易日历仅覆盖到 {calendar_end}，无法校验 {end}")

    sessions = expected_sessions(start, end, calendar_obj=calendar_obj)
    if not sessions:
        raise DataCoverageError(f"{start}~{end} 没有可用交易日")
    gaps: list[CoverageGap] = []
    for dataset in required:
        try:
            gaps.extend(_gaps_for_dataset(dataset, sessions, start, end, blocking=True))
        except Exception as exc:
            raise DataCoverageError(f"{dataset} 不可用：{exc}") from exc
    optional_gaps, warnings = _optional_gaps(optional, sessions, start, end)
    gaps.extend(optional_gaps)
    return CoverageReport(start, end, epoch, tuple(gaps), tuple(warnings))


def validate_backtest_coverage(
    start: datetime.date,
    end: datetime.date,
    *,
    config: dict[str, Any] | None = None,
    calendar_obj: Any | None = None,
) -> CoverageReport | None:
    """Raise when the requested interval has a blocking market-level gap."""
    from quantide.data.models.daily_bars import daily_bars

    if not getattr(daily_bars, "_initialized", False):
        return None
    calendar_api = _calendar_api(calendar_obj)
    start = calendar_api.ceiling(start, FrameType.DAY)
    end = calendar_api.floor(end, FrameType.DAY)
    data_end = getattr(daily_bars, "end", None)
    if isinstance(data_end, datetime.date):
        end = min(end, data_end)
    if start > end:
        return None
    config = config or {}
    optional: list[tuple[str, str | None]] = [("daily_basic", None)]
    benchmark = str(config.get("benchmark") or "").strip()
    if benchmark:
        optional.append(("index_bars", benchmark))
    from quantide.service.data_gaps import DataGapStore

    blocked = DataGapStore().blocking("daily_bars", start, end)
    if blocked:
        first = blocked[0]
        raise DataCoverageError(
            f"回测区间包含不可补全的日线缺口：{first.start}~{first.end}（{first.reason_code}）"
        )
    report = build_coverage_report(
        start,
        end,
        required=("daily_bars",),
        optional=tuple(optional),
        calendar_obj=calendar_obj,
    )
    if not report.ok:
        raise DataCoverageError(report.message(), report)
    for gap in report.gaps:
        if not gap.blocking:
            logger.warning(
                "可选数据缺口 {} {}~{}（{} 个交易日），不阻断回测",
                gap.dataset,
                gap.start,
                gap.end,
                gap.count,
            )
    return report


@dataclass(frozen=True)
class MinuteCoverageReport:
    """Per-symbol closed minute-bar coverage for one backtest range."""

    start: datetime.date
    end: datetime.date
    symbols: tuple[str, ...]
    sessions: tuple[datetime.date, ...]
    covered: tuple[str, ...]
    missing: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.missing

    def message(self) -> str:
        if self.ok:
            return ""
        detail = "、".join(self.missing)
        return (
            f"30 分钟回测缺少已收盘分钟行情：{detail} 在 {self.start}~{self.end} "
            "区间没有任何已收盘的 30 分钟 K 线。请先在同区间同步分钟行情，"
            "或调整回测标的/区间；系统不会用日线或未收盘 K 线代替。"
        )


def _minute_store(store: Any | None) -> Any:
    if store is not None:
        return store
    from quantide.data import get_minute_bars_store

    try:
        return get_minute_bars_store()
    except RuntimeError as exc:
        raise DataCoverageError(
            "30 分钟回测需要分钟行情，但本地分钟行情存储尚未初始化。"
            "请先完成数据初始化并同步 30 分钟历史行情。"
        ) from exc


def build_minute_coverage_report(
    start: datetime.date,
    end: datetime.date,
    *,
    symbols: Sequence[str] = (),
    store: Any | None = None,
    calendar_obj: Any | None = None,
) -> MinuteCoverageReport | None:
    """Check that each requested symbol has closed minute bars in the range.

    Returns ``None`` when there is nothing to check (no configured symbols).
    The report itself is observational: a symbol only counts as missing when
    the whole requested range has no completed bar, so ordinary suspensions do
    not block a 30m backtest. Partial coverage is logged as a warning.
    """
    resolved = tuple(
        dict.fromkeys(str(symbol).strip() for symbol in symbols if str(symbol).strip())
    )
    if not resolved or start > end:
        return None
    minute_store = _minute_store(store)
    available = minute_store.available_sessions(list(resolved), start, end)
    covered = tuple(symbol for symbol in resolved if available.get(symbol))
    missing = tuple(symbol for symbol in resolved if not available.get(symbol))
    try:
        sessions = expected_sessions(start, end, calendar_obj=calendar_obj)
    except Exception:
        # Presence is the blocking contract; the session count is only a warning.
        sessions = ()
    for symbol in covered:
        if len(available[symbol]) < len(sessions):
            logger.warning(
                "30 分钟行情部分覆盖：{} 在 {}~{} 只有 {} / {} 个交易日有数据",
                symbol,
                start,
                end,
                len(available[symbol]),
                len(sessions),
            )
    return MinuteCoverageReport(start, end, resolved, sessions, covered, missing)


def validate_minute_backtest_coverage(
    start: datetime.date,
    end: datetime.date,
    *,
    config: dict[str, Any] | None = None,
    symbols: Sequence[str] | None = None,
    store: Any | None = None,
    calendar_obj: Any | None = None,
) -> MinuteCoverageReport | None:
    """Raise a Chinese error when a 30m run has no closed minute bars.

    Symbols are read from the same strategy config aliases used by shadow
    execution, so the preflight sees exactly the symbols the strategy would
    trade. A strategy that only picks symbols at runtime is skipped: there is
    no static target list to verify.
    """
    if symbols is None:
        from quantide.service.shadow_support import config_symbols

        symbols = config_symbols(config, include_universe=True)
    report = build_minute_coverage_report(
        start,
        end,
        symbols=symbols,
        store=store,
        calendar_obj=calendar_obj,
    )
    if report is None or report.ok:
        return report
    raise DataCoverageError(report.message(), report)


def _coerce_bound_date(value: Any) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return None


def _store_date_bounds(
    store: Any, *, require_initialized: bool = True
) -> tuple[datetime.date, datetime.date] | None:
    if require_initialized and not getattr(store, "_initialized", False):
        return None
    start = _coerce_bound_date(getattr(store, "start", None))
    end = _coerce_bound_date(getattr(store, "end", None))
    if start is not None and end is not None and start <= end:
        return start, end
    return None


def _minute_store_date_bounds() -> tuple[datetime.date, datetime.date] | None:
    try:
        from quantide.data import get_minute_bars_store

        return _store_date_bounds(get_minute_bars_store(), require_initialized=False)
    except Exception:
        return None


def default_backtest_date_window(
    interval: str = "1d",
) -> tuple[str, str, tuple[str, str] | None]:
    """Return ``(start_iso, end_iso, local_range)`` aligned to locally synced bars."""
    from quantide.data.models.daily_bars import daily_bars

    bounds = _store_date_bounds(daily_bars, require_initialized=True)
    if str(interval or "").strip().lower() == "30m":
        minute_bounds = _minute_store_date_bounds()
        if bounds is not None and minute_bounds is not None:
            inter_start = max(bounds[0], minute_bounds[0])
            inter_end = min(bounds[1], minute_bounds[1])
            if inter_start <= inter_end:
                start_iso, end_iso = inter_start.isoformat(), inter_end.isoformat()
                return start_iso, end_iso, (start_iso, end_iso)
        if bounds is not None:
            return bounds[0].isoformat(), bounds[1].isoformat(), None
    elif bounds is not None:
        start_iso, end_iso = bounds[0].isoformat(), bounds[1].isoformat()
        return start_iso, end_iso, (start_iso, end_iso)
    today = datetime.date.today()
    fallback_start = (today - datetime.timedelta(days=365)).isoformat()
    return fallback_start, today.isoformat(), None


def check_local_backtest_range(
    start_date: datetime.date,
    end_date: datetime.date,
    interval: str = "1d",
) -> tuple[tuple[str, str], tuple[str, str]] | None:
    """Return ``(local_range, adjusted_range)`` when requested dates exceed local bars."""
    _, _, local_range = default_backtest_date_window(interval)
    if local_range is None:
        return None
    local_start = datetime.date.fromisoformat(local_range[0])
    local_end = datetime.date.fromisoformat(local_range[1])
    eff_start, eff_end = start_date, end_date
    try:
        from quantide.data.models.calendar import calendar as market_calendar

        eff_start = market_calendar.ceiling(start_date, FrameType.DAY)
        eff_end = market_calendar.floor(end_date, FrameType.DAY)
    except Exception:
        pass
    if eff_start >= local_start and eff_end <= local_end:
        return None
    adj_start = max(start_date, local_start)
    adj_end = min(end_date, local_end)
    if adj_start > adj_end:
        adj_start, adj_end = local_start, local_end
    return local_range, (adj_start.isoformat(), adj_end.isoformat())
