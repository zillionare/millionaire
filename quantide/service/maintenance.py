"""Daily maintenance orchestration shared by scheduled and catch-up runs."""

import asyncio
import dataclasses
import datetime
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.config.paths import get_app_config_dir
from quantide.config.settings import get_settings
from quantide.core.atomic_files import write_json
from quantide.core.market_time import market_now
from quantide.data.coverage import trading_sessions
from quantide.data.models.calendar import calendar
from quantide.service.data_backfill import BackfillWindow
from quantide.service.data_sync import SyncParams, data_sync_service

if TYPE_CHECKING:
    from quantide.data.fetchers.budget import DataSourceBudget

MAJOR_INDICES = ["000001.SH", "000300.SH", "000905.SH", "399001.SZ", "399006.SZ"]

#: Default schedule for ``daily_bars_sync`` (17:35 main run, 18:35 retry on weekdays).
DEFAULT_DAILY_SYNC_CRON = "35 17,18 * * 1-5"
DEFAULT_DAILY_READY_TIME = datetime.time(17, 35)

MAX_BACKFILL_WINDOWS_PER_RUN = 12
#: Base/ceiling for the expiring backoff applied to an unrepaired limit-field
#: gap.  The gap stays retryable and is re-planned once the deadline passes, so
#: a fixed credential/quota or added market/price band is picked up again; it is
#: never permanently sealed.
LIMIT_BACKOFF_BASE = datetime.timedelta(hours=6)
LIMIT_BACKOFF_MAX = datetime.timedelta(days=1)


def _parse_earliest_cron_time(cron_expr: str) -> datetime.time:
    """Extract the earliest daily (hour, minute) from a 5-field cron expression."""
    fields = str(cron_expr or "").strip().split()
    if len(fields) < 2:
        return DEFAULT_DAILY_READY_TIME
    minute_part, hour_part = fields[0], fields[1]
    try:
        minutes = sorted(int(token) for token in minute_part.split(",") if token.isdigit())
        hours = sorted(int(token) for token in hour_part.split(",") if token.isdigit())
        if minutes and hours:
            return datetime.time(hours[0], minutes[0])
    except ValueError:
        pass
    return DEFAULT_DAILY_READY_TIME


def daily_sync_ready_time() -> datetime.time:
    """Return the configured daily sync cutoff time shared with the scheduler."""
    try:
        from quantide.web.pages.system.job_definitions import PREDEFINED_JOBS

        cron_expr = str(
            PREDEFINED_JOBS.get("daily_bars_sync", {}).get("cron") or DEFAULT_DAILY_SYNC_CRON
        )
        return _parse_earliest_cron_time(cron_expr)
    except Exception:
        return DEFAULT_DAILY_READY_TIME


def published_history_end(
    end_date: datetime.date | None = None,
    *,
    now: datetime.datetime | None = None,
) -> datetime.date | None:
    """Return the latest trade date whose EOD data is expected to be published.

    Uses the same cutoff time as the scheduled ``daily_bars_sync`` job so an
    initialization run before EOD publication (e.g. 15:47 before 17:35) stops at
    the previous trading day and lets the scheduled job fetch today cleanly.
    """
    moment = now or market_now()
    today = moment.date()
    candidate = end_date if end_date is not None else calendar.last_trade_date()
    if isinstance(candidate, datetime.datetime):
        candidate = candidate.date()
    if candidate is None:
        return None
    if candidate < today:
        return candidate
    trading = calendar.is_trade_day(today)
    if trading and moment.time() >= daily_sync_ready_time():
        return today
    try:
        return calendar.day_shift(today, -1 if trading else 0)
    except Exception:
        return candidate


class MaintenanceResult(str):
    """String-compatible maintenance outcome with an explicit scheduler state."""

    status: str
    completed_windows: int
    remaining_windows: int
    reason_code: str

    def __new__(
        cls,
        message: str,
        *,
        status: str,
        completed_windows: int = 0,
        remaining_windows: int = 0,
        reason_code: str = "",
    ) -> "MaintenanceResult":
        result = str.__new__(cls, message)
        result.status = status
        result.completed_windows = completed_windows
        result.remaining_windows = remaining_windows
        result.reason_code = reason_code
        return result


def maintain_data() -> MaintenanceResult:
    """Fill the tail first, then walk historical gaps backward from ``epoch``."""
    settings = get_settings()
    now = market_now()
    end = published_history_end(now.date(), now=now)
    if end is None:
        raise RuntimeError("无法确定已收盘的数据维护日期，请检查交易日历")
    windows = _backfill_windows(settings.epoch, end)
    if not windows:
        _trigger_factor_refresh()
        deferred = _deferred_gap_summary()
        return MaintenanceResult(
            f"数据已完整，无需补全{deferred}",
            status="completed",
        )

    deadline = _history_deadline(now)
    completed, skipped, paused = _run_backfill_windows(list(windows), deadline=deadline)
    if completed:
        _trigger_factor_refresh()
    remaining = max(0, len(windows) - completed - skipped)
    suffix = f"，剩余 {remaining} 个窗口" if remaining else ""
    skipped_text = f"，跳过 {skipped} 个窗口" if skipped else ""
    pause_text = f"，已暂停：{paused}" if paused else ""
    if paused:
        status = "blocked" if completed == 0 else "partial"
        reason_code = paused.split(":", 1)[0]
    elif remaining:
        status = "partial"
        reason_code = "window_limit"
    elif skipped:
        status = "partial"
        reason_code = "skipped_windows"
    else:
        status = "completed"
        reason_code = ""
    return MaintenanceResult(
        f"数据维护完成 {completed} 个窗口{suffix}{skipped_text}{pause_text}",
        status=status,
        completed_windows=completed,
        remaining_windows=remaining,
        reason_code=reason_code,
    )


def _history_deadline(now: datetime.datetime) -> datetime.datetime | None:
    """Avoid starting another multi-minute historical window across the daily run."""
    due = datetime.datetime.combine(now.date(), daily_sync_ready_time(), tzinfo=now.tzinfo)
    if now >= due or now.weekday() >= 5:
        return None
    try:
        if not calendar.is_trade_day(now.date()):
            return None
    except Exception:
        pass
    return due - datetime.timedelta(minutes=10)


def _history_due(deadline: datetime.datetime | None) -> bool:
    return deadline is not None and market_now() >= deadline


def _run_backfill_windows(
    windows: list[BackfillWindow], *, deadline: datetime.datetime | None = None
) -> tuple[int, int, str]:
    completed = skipped = 0
    paused = ""
    for window in windows[:MAX_BACKFILL_WINDOWS_PER_RUN]:
        if _history_due(deadline):
            paused = paused or "daily_due: 为盘后日线维护预留时间"
            break
        if paused and window.phase == "minute":
            continue
        outcome = _run_backfill_window(window)
        if outcome == "ok":
            completed += 1
        elif outcome == "skip":
            skipped += 1
        elif window.phase == "minute" and outcome.startswith(("transient:", "rate_limited:")):
            # A minute publisher outage must not strand independent daily history.
            paused = outcome
        elif window.phase == "gap_retry" and outcome.startswith("missing_adj_factor:"):
            # The source-side gap is isolated to its asset/date.  It remains in
            # the gap store and risk-event center for manual retry, while other
            # maintenance windows continue in this pass.
            skipped += 1
        else:
            paused = outcome
            break
    return completed, skipped, paused


def _deferred_gap_summary() -> str:
    """Describe still-open limit/minute gaps so an empty plan never reads complete.

    A gap inside its backoff is intentionally deferred, not resolved; the summary
    says so and the next run re-probes it once the deadline passes.
    """
    from quantide.service.data_gaps import DataGapStore

    try:
        active = DataGapStore().active()
    except Exception:
        return ""
    if not active:
        return ""
    blocked = sum(1 for record in active if record.reason_code == "limit_fields_source_blocked")
    pending = sum(1 for record in active if record.reason_code == "limit_fields_pending")
    parts = []
    if blocked:
        parts.append(f"{blocked} 段涨跌停字段待源恢复后重试")
    if pending:
        parts.append(f"{pending} 段涨跌停字段待补齐")
    return f"；仍有 {('、'.join(parts))}，稍后自动重试" if parts else ""


def _current_dataset_dates() -> dict[str, set[datetime.date]]:
    """Return locally stored sessions per dataset the active source can serve.

    A dataset the effective source cannot provide (e.g. ``daily_basic`` or
    ``index_bars`` under BaoStock-only) is never reported missing: planning it
    would consume every window slot with work the executor silently skips and
    starve older, genuinely repairable daily gaps.
    """
    from quantide.data import get_index_bars_store
    from quantide.data.models.daily_bars import daily_bars
    from quantide.data.models.daily_basic import daily_basic

    basic_dates: set[datetime.date] = set()
    candidates: dict[str, set[datetime.date]] = {
        "daily_bars": set(daily_bars.available_dates),
    }
    if _dataset_planned("daily_basic"):
        daily_basic.load()
        basic_dates = (
            set(daily_basic.data["date"].to_list()) if not daily_basic.data.is_empty() else set()
        )
        candidates["daily_basic"] = basic_dates
    if _dataset_planned("index_bars"):
        try:
            candidates["index_bars"] = set(get_index_bars_store().available_dates)
        except Exception:
            pass
    return candidates


def _dataset_planned(dataset: str) -> bool:
    """Report whether the active source can serve ``dataset`` for planning."""
    from quantide.data.fetchers.registry import get_data_fetcher

    try:
        fetcher = get_data_fetcher()
    except Exception:
        return False
    checker = getattr(fetcher, "supports_dataset", None)
    if callable(checker):
        return bool(checker(dataset))
    from quantide.config.settings import get_data_source
    from quantide.data.fetchers.capabilities import supports_dataset

    return supports_dataset(get_data_source(), dataset)


def _missing_by_dataset(
    epoch: datetime.date,
    end: datetime.date,
    sessions: set[datetime.date],
    candidates: Mapping[str, set[datetime.date]],
    store: Any,
) -> dict[str, set[datetime.date]]:
    datasets: dict[str, set[datetime.date]] = {}
    for dataset, available in candidates.items():
        missing = sessions - available
        blocked: set[datetime.date] = set()
        for record in store.blocking(dataset, epoch, end):
            blocked.update(day for day in sessions if record.start <= day <= record.end)
        missing -= blocked
        if missing:
            datasets[dataset] = missing
    return datasets


def _backfill_windows(
    epoch: datetime.date,
    end: datetime.date,
) -> tuple[BackfillWindow, ...]:
    from quantide.data.models.daily_bars import daily_bars
    from quantide.service.data_backfill import plan_backfill
    from quantide.service.data_gaps import DataGapStore

    sessions = set(trading_sessions(calendar, epoch, end))
    candidates = _current_dataset_dates()
    gap_store = DataGapStore()
    gap_retry = _asset_gap_windows(gap_store, epoch, end)
    datasets = _missing_by_dataset(epoch, end, sessions, candidates, gap_store)
    upgrade = _field_upgrade_windows(
        epoch, end, sessions, candidates.get("daily_bars", set()), gap_store
    )
    windows = plan_backfill(
        epoch,
        end,
        datasets,
        available_end=getattr(daily_bars, "end", None),
    )
    minute = _minute_stage_windows(epoch, end)
    # Keep the latest daily decision first. Reserve a turn for minute data
    # even when years of daily history exceed the per-run window budget.
    tail = tuple(window for window in windows if window.phase == "tail")
    backlog = gap_retry + upgrade + tuple(window for window in windows if window.phase != "tail")
    return tail + backlog[:2] + minute[:1] + backlog[2:] + minute[1:]


def _asset_gap_windows(
    gap_store: Any, epoch: datetime.date, end: datetime.date
) -> tuple[BackfillWindow, ...]:
    """Retry unresolved asset-level daily gaps even when their date has other rows."""
    from quantide.service.local_market_rules import listed_daily_gaps

    attempts: dict[tuple[datetime.date, datetime.date], int] = {}
    for record in listed_daily_gaps(gap_store.active()):
        if record.is_cooling():
            continue
        start = max(epoch, record.start)
        stop = min(end, record.end)
        if start <= stop:
            key = (start, stop)
            attempts[key] = min(attempts.get(key, record.attempts), record.attempts)
    if not attempts:
        return ()
    # Retry one date per pass. A persistent gap must not starve older dates.
    start, stop = max(attempts, key=lambda key: (-attempts[key], key))
    return (BackfillWindow(start, stop, "gap_retry", ("daily_bars",)),)


def _minute_stage_windows(
    epoch: datetime.date,
    end: datetime.date,
) -> tuple[BackfillWindow, ...]:
    """Return the missing minute backlog as its own independent work item.

    The minute stage is not a function of daily/daily_basic/index coverage, so
    an interrupted minute download must keep producing a window even when every
    daily dataset is complete; otherwise the next run reports "data complete"
    and never retries the remaining minute slots.  The scan range is the saved
    mode's resolved window (recent one year clipped to the floor), *not* the
    whole history, so planning and execution cover the same sessions.  A scan
    failure is raised, not swallowed, so the run reports the failure instead of
    claiming completeness.
    """
    from quantide.service.minute30_plan import saved_minute_sync_fields
    from quantide.service.minute_gaps import missing_minute_windows

    fields = saved_minute_sync_fields()
    if not fields.include_minute:
        return ()
    saved_start = getattr(fields, "start", None)
    saved_end = getattr(fields, "end", None)
    start = max(epoch, saved_start) if saved_start else epoch
    stop = min(end, saved_end) if saved_end else end
    if start > stop:
        return ()
    windows = missing_minute_windows(
        start,
        stop,
        assets=list(fields.minute_assets) or None,
        exchanges=list(fields.minute_exchanges) or None,
        calendar_obj=calendar,
    )
    return tuple(
        BackfillWindow(window.start, window.end, "minute", ("minute_bars",)) for window in windows
    )


def _field_upgrade_windows(
    epoch: datetime.date,
    end: datetime.date,
    sessions: set[datetime.date],
    daily_available: set[datetime.date],
    gap_store: Any | None = None,
) -> tuple[BackfillWindow, ...]:
    """Plan a bounded refetch of existing sessions whose limit fields are NULL.

    A source upgrade (BaoStock-only to Tushare) must backfill ``up_limit`` /
    ``down_limit`` on rows that already exist.  The daily store skips stored
    dates, so those days need an explicit refetch.  Only dates the newly active
    source actually supports are planned, and the plan is bounded to
    ``MAX_BACKFILL_WINDOWS_PER_RUN`` month windows so it cannot crowd out older
    genuine daily gaps.  Missing rows are *not* treated as suspensions here;
    the refetch either fills the fields or the day stays a reported gap.  A
    session already recorded as a non-retryable limit-field gap (a source that
    genuinely has no band for it) is not planned again, so it never loops.
    """
    if not _dataset_planned("limit_price"):
        return ()
    stored = sessions & daily_available
    if not stored:
        return ()
    missing_fields = _days_missing_limit_fields(sorted(stored))
    # A date whose stored rows lack an entire market the active source now
    # supports (e.g. BJ after a BaoStock-to-Tushare switch) is also incomplete,
    # even when its SH/SZ rows carry limit fields.  ``daily_bars`` dedupes by
    # (date, asset), so a refetch adds the new market without dropping others.
    missing_fields |= _days_missing_supported_market(sorted(stored))
    missing_fields = _exclude_cooling_limit_gaps(missing_fields, end, gap_store)
    if not missing_fields:
        return ()
    from quantide.service.data_backfill import plan_backfill

    windows = plan_backfill(
        epoch,
        end,
        {"daily_bars": missing_fields},
        available_end=end,
    )
    return tuple(
        BackfillWindow(window.start, window.end, "upgrade", window.datasets) for window in windows
    )[:MAX_BACKFILL_WINDOWS_PER_RUN]


def _exclude_cooling_limit_gaps(
    days: set[datetime.date], end: datetime.date, gap_store: Any | None
) -> set[datetime.date]:
    """Defer days whose limit-field gap is inside its backoff window.

    Only a still-cooling retryable gap is skipped, so the window is parked until
    its deadline and then re-probed — never permanently withheld.
    """
    if not days:
        return days
    from quantide.service.data_gaps import DataGapStore

    store = gap_store or DataGapStore()
    cooling: set[datetime.date] = set()
    for record in store.cooling("daily_bars", min(days), end):
        if record.reason_code not in {"limit_fields_pending", "limit_fields_source_blocked"}:
            continue
        cooling.update(day for day in days if record.start <= day <= record.end)
    return days - cooling


def _days_missing_supported_market(days: list[datetime.date]) -> set[datetime.date]:
    """Return stored sessions missing a market that had *listed* securities that day.

    ``daily_bars.available_dates`` is date-granular, so a date holding only the
    old source's SH/SZ rows still looks present.  A date where some market the
    active source serves has listed securities (per each security's listing
    lifespan) but **no** stored row for that market is planned for a refetch;
    ``daily_bars`` upserts by ``(date, asset)`` so existing markets are kept.

    A market is only required once it had a listed security on that day: before
    the Beijing exchange opened, BJ is never expected, so a BaoStock-to-Tushare
    switch does not re-grab pre-listing history forever.
    """
    supported = _source_supported_markets()
    if not supported or not days:
        return set()
    present = _stored_markets_by_day(days)
    expected = _listed_markets_by_day(days, supported)
    return {
        day
        for day in days
        if (expected.get(day, set()) - supported.intersection(present.get(day, set())))
    }


def _listed_markets_by_day(
    days: list[datetime.date], supported: set[str]
) -> dict[datetime.date, set[str]]:
    """Return, per day, the markets with at least one listed security that day."""
    from quantide.data.models.stocks import stock_list

    if stock_list.size == 0:
        return {}
    expected: dict[datetime.date, set[str]] = {}
    for row in stock_list.data.to_dicts():
        market = str(row.get("asset") or "").rsplit(".", 1)[-1].upper()
        if market not in supported:
            continue
        listed = _as_date(row.get("list_date")) or datetime.date.min
        delisted = _as_date(row.get("delist_date")) or datetime.date.max
        for day in days:
            if listed <= day <= delisted:
                expected.setdefault(day, set()).add(market)
    return expected


def _as_date(value: Any) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    return value if isinstance(value, datetime.date) else None


def _source_supported_markets() -> set[str]:
    """Return the markets the active daily source advertises."""
    from quantide.data.fetchers.capabilities import SOURCE_CAPABILITIES
    from quantide.data.fetchers.registry import get_data_fetcher

    try:
        fetcher = get_data_fetcher()
        source = fetcher.minute_source_name() if hasattr(fetcher, "minute_source_name") else ""
        primary = (
            fetcher.primary_source_for("daily_bars")
            if hasattr(fetcher, "primary_source_for")
            else None
        )
    except Exception:
        return set()
    capability = SOURCE_CAPABILITIES.get(primary or source or "")
    return set(capability.exchanges) if capability else set()


def _stored_markets_by_day(days: list[datetime.date]) -> dict[datetime.date, set[str]]:
    """Return the distinct markets each stored session currently has."""
    from quantide.data.models.daily_bars import daily_bars

    frame = daily_bars.get(start=days[0], end=days[-1], eager_mode=True, cols=["date", "asset"])
    if frame is None or frame.is_empty():
        return {}
    import polars as pl

    present = (
        frame.with_columns(
            pl.col("date").cast(pl.Date),
            pl.col("asset").str.split(".").list.last().alias("market"),
        )
        .group_by("date")
        .agg(pl.col("market").unique().alias("markets"))
    )
    wanted = set(days)
    return {day: set(markets) for day, markets in present.iter_rows() if day in wanted}


def _days_missing_limit_fields(days: list[datetime.date]) -> set[datetime.date]:
    """Return stored sessions whose ``up_limit`` or ``down_limit`` is NULL for any asset.

    Both fields are checked: a day that has ``up_limit`` but a NULL ``down_limit``
    is still an incomplete row a source upgrade must repair.
    """
    from quantide.data.models.daily_bars import daily_bars

    if not days:
        return set()
    start, end = days[0], days[-1]
    frame = daily_bars.get(start=start, end=end, eager_mode=True)
    if frame is None or frame.is_empty():
        return set()
    import polars as pl

    checks = [
        pl.col(name).is_null() for name in ("up_limit", "down_limit") if name in frame.columns
    ]
    if not checks:
        return set()
    missing = (
        frame.with_columns(pl.col("date").cast(pl.Date))
        .filter(pl.any_horizontal(checks))
        .select("date")
        .unique()
    )
    candidates = {day for day in missing["date"].to_list() if isinstance(day, datetime.date)}
    return candidates & set(days)


def _source_budget() -> "DataSourceBudget":
    from quantide.data.fetchers.budget import NoQuotaBudget, budget_for_fetcher
    from quantide.data.fetchers.registry import get_data_fetcher

    try:
        return budget_for_fetcher(get_data_fetcher())
    except Exception:
        return NoQuotaBudget(get_settings().data_source)


def _build_backfill_sync_params(window: BackfillWindow) -> SyncParams:
    """Build ``SyncParams`` for one maintenance window respecting saved ``minute30_mode``.

    A ``minute`` window runs the minute stage only: a historical minute download
    must not depend on today's ``daily_basic`` publication or permission.  An
    ``upgrade`` window refetches its stored dates' auxiliary fields explicitly.
    The tail window keeps the daily pipeline plus the saved minute scope.
    """
    if window.phase == "minute":
        from quantide.service.minute30_plan import saved_minute_sync_fields

        fields = saved_minute_sync_fields()
        return SyncParams(
            window.start,
            window.end,
            include_minute=fields.include_minute,
            minute_assets=list(fields.minute_assets),
            minute_exchanges=list(fields.minute_exchanges),
            stages=["minute_bars"],
            origin="minute30_maintenance",
        )
    if window.phase == "upgrade":
        # Refetch only the stored sessions the upgrade flagged, never the whole
        # window: absent neighbouring days must not be written.
        refetch = sorted(_upgrade_target_dates(window))
        return SyncParams(
            window.start,
            window.end,
            index_codes=MAJOR_INDICES,
            include_minute=False,
            stages=["daily_bars"],
            daily_refetch_dates=refetch,
        )
    if window.phase == "gap_retry":
        return SyncParams(
            window.start,
            window.end,
            include_minute=False,
            stages=["daily_bars"],
            daily_refetch_dates=sorted(trading_sessions(calendar, window.start, window.end)),
        )
    if window.phase != "tail":
        return SyncParams(
            window.start,
            window.end,
            index_codes=MAJOR_INDICES,
            include_minute=False,
        )
    from quantide.service.minute30_plan import saved_minute_sync_fields

    fields = saved_minute_sync_fields()
    return SyncParams(
        window.start,
        window.end,
        index_codes=MAJOR_INDICES,
        include_minute=fields.include_minute,
        minute_assets=list(fields.minute_assets),
        minute_exchanges=list(fields.minute_exchanges),
    )


def _check_asset_gap_retry(window: BackfillWindow) -> str:
    from quantide.service.data_gaps import DataGapStore
    from quantide.service.local_market_rules import listed_daily_gaps

    gaps = [
        record
        for record in listed_daily_gaps(DataGapStore().active())
        if record.overlaps(window.start, window.end)
    ]
    if gaps:
        return f"missing_adj_factor: {len(gaps)} 个资产日期仍待补齐"
    return "ok"


def _failed_datasets(window: BackfillWindow, result: Any) -> tuple[tuple[str, ...], str]:
    """Attribute a failed tail to its unfinished stages, including the optional minute stage."""
    from quantide.data.models.sync_task import SYNC_STAGES, DataSyncTask
    from quantide.service.minute_backfill import _minute_source_scope

    done = set(result.stage_list()) if isinstance(result, DataSyncTask) else set()
    minute_only = window.phase == "minute"
    if window.phase == "tail" and isinstance(result, DataSyncTask):
        minute_only = set(SYNC_STAGES) - done == {"minute_bars"}
    if minute_only:
        try:
            source = _minute_source_scope(None, None)[0]
        except Exception:
            source = ""
        return ("minute_bars",), source
    return tuple(ds for ds in window.datasets if ds not in done), get_settings().data_source


def _record_backfill_failure(window: BackfillWindow, result: Any, budget: Any) -> str:
    from quantide.data.fetchers.budget import DataSourceErrorKind, retryable
    from quantide.service.data_gaps import record_data_gap

    error = str(result.error or result.message) if result else "数据维护失败"
    from quantide.data.fetchers.budget import NoQuotaBudget
    from quantide.data.models.sync_task import DataSyncTask

    datasets, source = _failed_datasets(window, result)
    if isinstance(result, DataSyncTask):
        for completed in set(result.stage_list()).intersection(window.datasets):
            _resolve_gap(completed, window)
    if datasets == ("minute_bars",) and source != get_settings().data_source:
        budget = NoQuotaBudget(source)
    kind = budget.classify(error)
    budget.observe(RuntimeError(error))
    for dataset in datasets:
        record_data_gap(
            dataset=dataset,
            start=window.start,
            end=window.end,
            reason_code=kind.value,
            source=source,
            retryable=retryable(kind),
        )
    if kind in {DataSourceErrorKind.AUTH_ERROR, DataSourceErrorKind.PERMISSION_DENIED}:
        return f"{kind.value}: {error}"
    if retryable(kind):
        return f"{kind.value}: {error}"
    return "skip"


def _run_backfill_window(window: BackfillWindow) -> str:
    from quantide.data.fetchers.budget import BudgetDecision

    budget = _source_budget()
    decision = budget.acquire()
    if decision is BudgetDecision.EXHAUSTED:
        return "quota_exhausted"
    if decision is BudgetDecision.DELAY:
        return "rate_limited"
    task = data_sync_service.create_task(_build_backfill_sync_params(window))
    ran = data_sync_service.run(task.task_id, background=True)
    # An upgrade window always re-reads stored rows for verification, whether the
    # task reported success (a source that returned NULL limits) or failure (a
    # transient stop that may have written only part).  The failed task's own
    # record is handed to verification so it classifies the source from the real
    # outcome, never from a guessed recent task.
    if window.phase == "upgrade":
        result = None if ran else data_sync_service.get_task(task.task_id)
        return _confirm_upgrade(window, result)
    if ran:
        if window.phase == "gap_retry":
            return _check_asset_gap_retry(window)
        for dataset in window.datasets:
            _resolve_gap(dataset, window)
        return "ok"
    result = data_sync_service.get_task(task.task_id)
    if window.phase == "minute" and getattr(result, "status", "") == "cancelled":
        return "interrupted: 分钟回补已暂停，已保存的进度将在下次维护时续传"
    return _record_backfill_failure(window, result, budget)


def _confirm_upgrade(window: BackfillWindow, result: Any = None) -> str:
    """Verify an upgrade window from stored rows, on success *and* failure.

    The check reads the still-incomplete sessions in the window (NULL ``up_limit``
    or ``down_limit``, or a listed market with no stored row):
    * repaired -> resolve the gap and report "ok";
    * unrepaired and a *reliable* source signal (a real failed task classified as
      auth/permission/quota/empty, or a definitive "no natural band" business
      proof) -> record a retryable gap with an **expiring backoff** that the user
      sees in the maintenance summary.  Nothing is permanently sealed, so a fixed
      credential/quota or added market/price band is retried after the deadline;
    * a plain transient/unknown miss -> a retryable pending gap with a short
      backoff.  Neither branch ever marks the window permanently unfillable.
    """
    sessions = sorted(trading_sessions(calendar, window.start, window.end))
    remaining = _days_missing_limit_fields(sessions) | _days_missing_supported_market(sessions)
    if not remaining:
        _resolve_gap("daily_bars", window)
        return "ok"
    from quantide.service.data_gaps import record_data_gap

    source_blocked = _upgrade_source_blocked(result)
    retry_after = datetime.datetime.now() + _upgrade_backoff(window, source_blocked)
    reason = "limit_fields_source_blocked" if source_blocked else "limit_fields_pending"
    record_data_gap(
        dataset="daily_bars",
        start=window.start,
        end=window.end,
        reason_code=reason,
        source=get_settings().data_source,
        retryable=True,
        retry_after=retry_after,
    )
    if source_blocked:
        return f"{reason}: {len(remaining)} 个交易日待补齐（源不可用，稍后重试）"
    return f"{reason}: {len(remaining)} 个交易日待补齐"


def _upgrade_source_blocked(result: Any) -> bool:
    """Classify the actual failed task; quota/auth/permission are retryable later."""
    if result is None:
        return False
    from quantide.data.fetchers.budget import DataSourceErrorKind, source_error_kind

    kind = source_error_kind(result.error or result.message or "")
    return kind in {
        DataSourceErrorKind.AUTH_ERROR,
        DataSourceErrorKind.PERMISSION_DENIED,
        DataSourceErrorKind.QUOTA_EXHAUSTED,
        DataSourceErrorKind.EMPTY_DATA,
    }


def _upgrade_backoff(window: BackfillWindow, source_blocked: bool) -> datetime.timedelta:
    """Exponential, capped backoff from the persisted attempt count for this window."""
    from quantide.service.data_gaps import DataGapStore

    prior = 0
    for record in DataGapStore().active():
        if (
            record.dataset == "daily_bars"
            and record.reason_code in {"limit_fields_pending", "limit_fields_source_blocked"}
            and record.start == window.start
            and record.end == window.end
        ):
            prior = max(prior, record.attempts)
    base = LIMIT_BACKOFF_MAX if source_blocked else LIMIT_BACKOFF_BASE
    scaled: datetime.timedelta = base * (2 ** min(prior, 6))
    return min(LIMIT_BACKOFF_MAX, scaled)


def _upgrade_target_dates(window: BackfillWindow) -> set[datetime.date]:
    """Return the stored sessions in ``window`` that the upgrade must refetch."""
    sessions = sorted(trading_sessions(calendar, window.start, window.end))
    return _days_missing_limit_fields(sessions) | _days_missing_supported_market(sessions)


def _resolve_gap(dataset: str, window: BackfillWindow, asset: str = "") -> None:
    from quantide.service.data_gaps import resolve_data_gap

    resolve_data_gap(dataset=dataset, start=window.start, end=window.end, asset=asset)


def _trigger_factor_refresh() -> None:
    try:
        from quantide.service.factor_tracking import scheduled_refresh

        # Maintenance is automatic invalidation, not an explicit recompute:
        # only factors whose raw inputs actually changed are refreshed.
        scheduled_refresh()
    except Exception as exc:
        logger.warning("行情维护完成后触发因子跟踪失败: {}", exc)


def maintenance_start(
    history: datetime.date,
    checkpoints: Iterable[datetime.date | datetime.datetime | None],
) -> datetime.date:
    """Retain the configured history floor and the earliest incomplete dataset."""
    normalized = [
        value.date() if isinstance(value, datetime.datetime) else value for value in checkpoints
    ]
    return max(history, min(value or history for value in normalized))


def _first_missing_session(
    history: datetime.date, end: datetime.date, available: Iterable[datetime.date]
) -> datetime.date:
    from quantide.data.models.calendar import calendar

    missing = set(trading_sessions(calendar, history, end)) - set(available)
    return min(missing) if missing else end


def _maintenance_checkpoints(
    history: datetime.date, end: datetime.date
) -> list[datetime.date | None]:
    from quantide.data import get_index_bars_store, get_index_weight_store, get_minute_bars_store
    from quantide.data.models.daily_bars import daily_bars
    from quantide.data.models.daily_basic import daily_basic

    daily_basic.load()
    basic_dates = (
        daily_basic.data["date"].unique().to_list() if not daily_basic.data.is_empty() else []
    )
    from quantide.service.minute_backfill import MINUTE_HISTORY_START, resolve_minute_assets
    from quantide.service.minute_gaps import coverage_starts

    minutes = coverage_starts(
        get_minute_bars_store(),
        resolve_minute_assets(None),
        max(history, MINUTE_HISTORY_START),
        end,
        "30",
    )
    return [
        _first_missing_session(history, end, daily_bars.available_dates),
        _first_missing_session(history, end, basic_dates),
        _first_missing_session(history, end, get_index_bars_store().available_dates),
        get_index_weight_store().end,
        _oldest_minute_checkpoint(minutes, history, end),
    ]


def _oldest_minute_checkpoint(
    last_dates: Mapping[str, datetime.date | None], history: datetime.date, end: datetime.date
) -> datetime.date:
    from quantide.data.fetchers.capabilities import SOURCE_CAPABILITIES
    from quantide.data.models.stocks import stock_list
    from quantide.service.minute_backfill import MINUTE_HISTORY_START, _date_value

    checkpoints = []
    for row in stock_list.data.to_dicts():
        if not SOURCE_CAPABILITIES["baostock"].supports(row["asset"]):
            continue
        listed = _date_value(row.get("list_date")) or history
        delisted = _date_value(row.get("delist_date")) or end
        if max(history, MINUTE_HISTORY_START, listed) > min(end, delisted):
            continue
        checkpoint = last_dates.get(row["asset"])
        if checkpoint is not None:
            checkpoints.append(checkpoint)
    return min(checkpoints) if checkpoints else end


#: Continuous auction hours on the exchange wall clock.
MORNING_SESSION = (datetime.time(9, 30), datetime.time(11, 30))
AFTERNOON_SESSION = (datetime.time(13, 0), datetime.time(15, 0))


@dataclasses.dataclass(frozen=True)
class SkippedJob:
    """A scheduled pass that had nothing to do; not recorded as a run failure."""

    message: str


def _market_session_open(now: datetime.datetime) -> bool:
    """Whether ``now`` is inside continuous trading on an open session day."""
    if now.weekday() >= 5:
        return False
    try:
        if not calendar.is_trade_day(now.date()):
            return False
    except Exception:
        # Calendar not loaded yet: the weekday check above is the fallback.
        pass
    tm = now.time()
    return MORNING_SESSION[0] <= tm <= MORNING_SESSION[1] or (
        AFTERNOON_SESSION[0] <= tm <= AFTERNOON_SESSION[1]
    )


def snapshot_accounts() -> str:
    """Persist actual account state, including empty portfolios and pending cancels."""
    from quantide.service.registry import BrokerRegistry

    registry = BrokerRegistry()
    count = 0
    errors: list[str] = []
    for item in registry.list():
        broker = registry.get(item["kind"], item["id"])
        on_day_close = getattr(broker, "on_day_close", None)
        if callable(on_day_close):
            try:
                asyncio.run(on_day_close())
                count += 1
            except Exception as exc:
                errors.append(f"{item['id']}: {exc}")
    if errors:
        raise RuntimeError(f"已保存 {count} 个账户的资产快照，失败：" + "; ".join(errors))
    return f"已保存 {count} 个账户的资产快照"


def snapshot_market() -> str | SkippedJob:
    """Persist the last received market snapshot during trading hours.

    The schedule only spans 9:00-15:55 on weekdays, so outside the continuous
    session (pre-open, lunch break, after close) and before any quote has
    arrived there is nothing to save: skip quietly with one log line instead
    of recording a failure.  A real write error still raises.
    """
    from quantide.service.quote_monitor import quote_monitor

    now = market_now()
    if not _market_session_open(now):
        logger.info("非交易时段，跳过行情快照（{}）", now.strftime("%Y-%m-%d %H:%M"))
        return SkippedJob("非交易时段，已跳过")
    rows = quote_monitor.snapshot(limit=10000)
    if not rows:
        logger.info("尚未收到行情，跳过行情快照")
        return SkippedJob("尚未收到行情，已跳过")
    now = datetime.datetime.now(datetime.UTC)
    # quote timestamps are datetimes; serialize deliberately at this boundary.
    encoded = [
        {
            key: value.isoformat() if isinstance(value, datetime.date) else value
            for key, value in row.items()
        }
        for row in rows
    ]
    destination = get_app_config_dir() / "market-snapshots" / f"{now.date()}.json"
    write_json(destination, {"captured_at": now.isoformat(), "quotes": encoded})
    return f"已保存 {len(rows)} 个标的的行情快照"
