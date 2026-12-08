"""Find internal minute-history gaps using stored bars and explicit suspension evidence."""

from __future__ import annotations

import dataclasses
import datetime
import json
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import polars as pl
from filelock import FileLock

from quantide.core.atomic_files import write_json
from quantide.data.coverage import _SessionCalendar, trading_sessions
from quantide.service.minute_backfill import (
    _asset_lifespans,
    asset_interval,
    resolve_minute_assets,
)

if TYPE_CHECKING:
    from quantide.data.stores.minute_bars import MinuteBarsStore


SUSPENSION_EVIDENCE_SCHEMA_VERSION = 2
SUSPENSION_EVIDENCE_SOURCE = "explicit_suspension"
#: Upper bound on minute gap windows produced per planning run.
MAX_MINUTE_GAP_WINDOWS = 12


def _evidence_path(store: MinuteBarsStore) -> Path:
    return Path(str(store._store_path) + ".suspensions.json")


def _validate_suspension_dates(
    raw_days: list[Any], *, raise_on_corrupt: bool, source_name: str
) -> list[str]:
    valid: list[str] = []
    for raw_day in raw_days:
        try:
            if not isinstance(raw_day, str):
                raise ValueError("date entry must be ISO YYYY-MM-DD string")
            text = raw_day.strip()
            if len(text) != 10 or text[4] != "-" or text[7] != "-":
                raise ValueError("date entry must match YYYY-MM-DD")
            parsed = datetime.date.fromisoformat(text)
        except ValueError as exc:
            if raise_on_corrupt:
                raise ValueError(f"本地停牌记录 {source_name} 含非法日期 {raw_day!r}") from exc
            continue
        valid.append(parsed.isoformat())
    return sorted(set(valid))


def _read_manifest_json(path: Path, *, raise_on_corrupt: bool) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if raise_on_corrupt:
            raise ValueError(f"本地停牌记录 {path.name} 不可读取：{exc}") from exc
        return None
    if isinstance(raw, dict):
        return raw
    if raise_on_corrupt:
        raise ValueError(f"本地停牌记录 {path.name} 格式无效")
    return None


def _parse_manifest_assets(
    assets: dict[Any, Any], *, raise_on_corrupt: bool, source_name: str
) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for asset, days in assets.items():
        if not isinstance(asset, str) or not asset.strip() or not isinstance(days, list):
            if raise_on_corrupt:
                raise ValueError(f"本地停牌记录 {source_name} 中标的 {asset!r} 的日期列表无效")
            continue
        cleaned = _validate_suspension_dates(
            days, raise_on_corrupt=raise_on_corrupt, source_name=source_name
        )
        if cleaned:
            result[asset.strip()] = cleaned
    return result


def read_minute_suspension_manifest(
    path: Path, *, raise_on_corrupt: bool = False
) -> dict[str, list[str]]:
    """Read v2 explicit minute suspension manifest; ignore unversioned/non-explicit files."""
    if not path.exists():
        return {}
    raw = _read_manifest_json(path, raise_on_corrupt=raise_on_corrupt)
    if raw is None:
        return {}
    schema_version = raw.get("schema_version")
    if (
        type(schema_version) is not int
        or schema_version != SUSPENSION_EVIDENCE_SCHEMA_VERSION
        or raw.get("source") != SUSPENSION_EVIDENCE_SOURCE
    ):
        # Legacy unversioned or non-explicit manifests may contain daily-gap
        # inferences (pre-R3). Ignore them so missing sessions are re-verified.
        return {}
    assets = raw.get("assets")
    if not isinstance(assets, dict):
        if raise_on_corrupt:
            raise ValueError(f"本地停牌记录 {path.name} 缺少 assets 映射")
        return {}
    return _parse_manifest_assets(assets, raise_on_corrupt=raise_on_corrupt, source_name=path.name)


def suspension_evidence(store: MinuteBarsStore) -> dict[str, list[str]]:
    """Load versioned explicit suspension evidence; ignore unversioned legacy files."""
    return read_minute_suspension_manifest(_evidence_path(store), raise_on_corrupt=False)


def record_suspensions(
    store: MinuteBarsStore,
    asset: str,
    start: datetime.date,
    end: datetime.date,
    inactive: Collection[datetime.date],
) -> None:
    """Persist only source-confirmed absences, replacing the checked interval."""
    path = _evidence_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".transaction.lock", timeout=30):
        evidence = suspension_evidence(store)
        previous = {
            day
            for day in evidence.get(asset, [])
            if not start.isoformat() <= day <= end.isoformat()
        }
        evidence[asset] = sorted(previous | {day.isoformat() for day in inactive})
        write_json(
            path,
            {
                "schema_version": SUSPENSION_EVIDENCE_SCHEMA_VERSION,
                "source": SUSPENSION_EVIDENCE_SOURCE,
                "assets": evidence,
            },
        )


def _complete_sessions(
    store: MinuteBarsStore, start: datetime.date, end: datetime.date, period: int
) -> dict[str, set[datetime.date]]:
    frame = cast(pl.LazyFrame, store.get(start=start, end=end, eager_mode=False))
    if "date" not in frame.collect_schema().names():
        return {}
    times = [
        (datetime.datetime.combine(start, opening) + datetime.timedelta(minutes=offset)).time()
        for opening in (datetime.time(9, 30), datetime.time(13))
        for offset in range(period, 121, period)
    ]
    valid = pl.col("date").dt.time().is_in(times) & pl.all_horizontal(
        [pl.col(key).is_finite() & (pl.col(key) > 0) for key in ("open", "high", "low", "close")]
    )
    complete = (
        frame.group_by("asset", pl.col("date").cast(pl.Date).alias("day"))
        .agg(pl.col("date").n_unique().alias("count"), valid.all().alias("valid"))
        .filter((pl.col("count") == len(times)) & pl.col("valid"))
        .collect()
    )
    result: dict[str, set[datetime.date]] = {}
    for asset, day in complete.select("asset", "day").iter_rows():
        result.setdefault(asset, set()).add(day)
    return result


def coverage_starts(
    store: MinuteBarsStore,
    assets: Iterable[str],
    start: datetime.date,
    end: datetime.date,
    period: str | int,
) -> dict[str, datetime.date | None]:
    """Return the first missing session per asset, or None for complete history."""
    from quantide.data.models.calendar import calendar

    complete = _complete_sessions(store, start, end, int(period))
    evidence, lifespans = suspension_evidence(store), _asset_lifespans()
    result: dict[str, datetime.date | None] = {}
    for asset in assets:
        first, last = asset_interval(lifespans.get(asset, {}), start, end)
        if first > last:
            result[asset] = None
            continue
        inactive = {datetime.date.fromisoformat(day) for day in evidence.get(asset, [])}
        result[asset] = _first_missing(calendar, first, last, complete.get(asset, set()) | inactive)
    return result


@dataclasses.dataclass(frozen=True)
class MinuteGapWindow:
    """One contiguous run of sessions still missing completed minute bars."""

    start: datetime.date
    end: datetime.date
    assets: tuple[str, ...]


def missing_minute_windows(
    start: datetime.date,
    end: datetime.date,
    *,
    assets: Iterable[str] | None = None,
    exchanges: Iterable[str] | None = None,
    period: str | int = "30",
    store: MinuteBarsStore | None = None,
    calendar_obj: _SessionCalendar | None = None,
) -> tuple[MinuteGapWindow, ...]:
    """Return session windows where the selected minute assets are still incomplete.

    Only explicit suspension evidence for that asset/day excuses a missing slot;
    a missing daily row is never read as a suspension.  The result is bounded to
    ``MAX_MINUTE_GAP_WINDOWS`` newest-first so one backfill run cannot report the
    whole multi-year history as a single unbounded window.  ``calendar_obj`` lets
    a caller (or test) supply the session calendar explicitly.
    """
    minute_store = store
    if minute_store is None:
        from quantide.data import get_minute_bars_store

        minute_store = get_minute_bars_store()
    resolved = resolve_minute_assets(assets, exchanges=exchanges)
    if not resolved or not _calendar_sessions(start, end, calendar_obj):
        return ()
    context = _MinuteGapContext(
        complete=_complete_sessions(minute_store, start, end, int(period)),
        evidence=suspension_evidence(minute_store),
        lifespans=_asset_lifespans(),
        calendar_obj=calendar_obj,
        start=start,
        end=end,
    )
    missing_by_day: dict[datetime.date, list[str]] = {}
    for asset in resolved:
        for day in _missing_days_for_asset(context, asset):
            missing_by_day.setdefault(day, []).append(asset)
    return _group_minute_windows(missing_by_day)


@dataclasses.dataclass(frozen=True)
class _MinuteGapContext:
    """Inputs shared by the per-asset missing-session scan.

    ``complete`` is scanned once for the whole window so the per-asset loop does
    not re-read every partition file for each of thousands of securities.
    """

    complete: dict[str, set[datetime.date]]
    evidence: dict[str, list[str]]
    lifespans: dict[str, Any]
    calendar_obj: _SessionCalendar | None
    start: datetime.date
    end: datetime.date


def _missing_days_for_asset(context: _MinuteGapContext, asset: str) -> list[datetime.date]:
    """Return sessions this asset has neither a complete bar nor suspension evidence."""
    covered = context.complete.get(asset, set())
    suspended = {datetime.date.fromisoformat(day) for day in context.evidence.get(asset, [])}
    first, last = asset_interval(context.lifespans.get(asset, {}), context.start, context.end)
    if first > last:
        return []
    return [
        day
        for day in _calendar_sessions(first, last, context.calendar_obj)
        if day not in covered and day not in suspended
    ]


def _calendar_sessions(
    start: datetime.date,
    end: datetime.date,
    calendar_obj: _SessionCalendar | None,
) -> list[datetime.date]:
    """Sessions from an injected calendar or the loaded global calendar."""
    if calendar_obj is not None:
        return trading_sessions(calendar_obj, start, end)
    from quantide.data.models.calendar import calendar as global_calendar

    return trading_sessions(global_calendar, start, end)


def _group_minute_windows(
    missing_by_day: dict[datetime.date, list[str]],
) -> tuple[MinuteGapWindow, ...]:
    """Collapse missing sessions into month-bounded, newest-first windows."""
    if not missing_by_day:
        return ()
    by_month: dict[tuple[int, int], set[datetime.date]] = {}
    for day in missing_by_day:
        by_month.setdefault((day.year, day.month), set()).add(day)
    windows: list[MinuteGapWindow] = []
    for key in sorted(by_month, reverse=True)[:MAX_MINUTE_GAP_WINDOWS]:
        days = sorted(by_month[key])
        assets = tuple(sorted({a for day in days for a in missing_by_day[day]}))
        windows.append(MinuteGapWindow(days[0], days[-1], assets))
    return tuple(windows)


def _first_missing(
    calendar: _SessionCalendar,
    start: datetime.date,
    end: datetime.date,
    covered: set[datetime.date],
) -> datetime.date | None:
    missing = set(trading_sessions(calendar, start, end)) - covered
    return min(missing) if missing else None
