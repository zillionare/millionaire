"""Daily maintenance orchestration shared by scheduled and catch-up runs."""

import asyncio
import datetime
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from loguru import logger

from quantide.config.paths import get_app_config_dir
from quantide.config.settings import get_settings
from quantide.core.atomic_files import write_json
from quantide.core.market_time import market_now, market_today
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
        from quantide.web.pages.system.jobs import PREDEFINED_JOBS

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
    if candidate is None:
        return None
    if candidate < today:
        return candidate
    if calendar.is_trade_day(today) and moment.time() >= daily_sync_ready_time():
        return today
    try:
        return calendar.day_shift(today, -1)
    except Exception:
        return candidate


def maintain_data() -> str:
    """Fill the tail first, then walk historical gaps backward from ``epoch``."""
    from quantide.service.minute_backfill import _minute_history_end

    settings = get_settings()
    end = _minute_history_end(market_today())
    if end is None:
        raise RuntimeError("无法确定已收盘的数据维护日期，请检查交易日历")
    windows = _backfill_windows(settings.epoch, end)
    if not windows:
        _trigger_factor_refresh()
        return "数据已完整，无需补全"

    completed = 0
    skipped = 0
    paused = ""
    for window in windows[:MAX_BACKFILL_WINDOWS_PER_RUN]:
        outcome = _run_backfill_window(window)
        if outcome == "ok":
            completed += 1
            continue
        if outcome == "skip":
            skipped += 1
            continue
        paused = outcome
        break
    if completed:
        _trigger_factor_refresh()
    processed = completed + skipped
    remaining = max(0, len(windows) - processed)
    suffix = f"，剩余 {remaining} 个窗口" if remaining else ""
    pause_text = f"，已暂停：{paused}" if paused else ""
    return f"数据维护完成 {completed} 个窗口{suffix}{pause_text}"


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
    # Tail first, then verified field upgrades, then historical gaps newest
    # first, with the independent minute backlog ordered after the daily work.
    tail = tuple(window for window in windows if window.phase == "tail")
    historical = tuple(window for window in windows if window.phase != "tail")
    return tail + upgrade + historical + minute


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
    missing_fields = _exclude_settled_limit_gaps(missing_fields, end, gap_store)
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


def _exclude_settled_limit_gaps(
    days: set[datetime.date], end: datetime.date, gap_store: Any | None
) -> set[datetime.date]:
    """Drop days already recorded as an unfillable limit-field gap."""
    if not days:
        return days
    from quantide.service.data_gaps import DataGapStore

    store = gap_store or DataGapStore()
    settled: set[datetime.date] = set()
    for record in store.blocking("daily_bars", min(days), end):
        if record.reason_code != "limit_fields_unavailable":
            continue
        settled.update(day for day in days if record.start <= day <= record.end)
    return days - settled


def _days_missing_supported_market(days: list[datetime.date]) -> set[datetime.date]:
    """Return stored sessions missing an entire market the active source now serves.

    ``daily_bars.available_dates`` is date-granular, so a date holding only the
    old source's SH/SZ rows still looks present.  A date where none of the
    active source's supported markets appear is planned for a full refetch; the
    store upserts by ``(date, asset)`` so existing markets are preserved.
    """
    supported = _source_supported_markets()
    if len(supported) <= 1 or not days:
        return set()
    present = _stored_markets_by_day(days)
    return {day for day, markets in present.items() if not set(markets) & supported}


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
        )
    if window.phase == "upgrade":
        from quantide.data.models.calendar import calendar

        refetch = list(trading_sessions(calendar, window.start, window.end))
        return SyncParams(
            window.start,
            window.end,
            index_codes=MAJOR_INDICES,
            include_minute=False,
            stages=["daily_bars"],
            daily_refetch_dates=refetch,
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


def _run_backfill_window(window: BackfillWindow) -> str:
    from quantide.data.fetchers.budget import BudgetDecision, DataSourceErrorKind, retryable
    from quantide.service.data_gaps import record_data_gap

    budget = _source_budget()
    decision = budget.acquire()
    if decision is BudgetDecision.EXHAUSTED:
        return "quota_exhausted"
    if decision is BudgetDecision.DELAY:
        return "rate_limited"
    task = data_sync_service.create_task(_build_backfill_sync_params(window))
    if data_sync_service.run(task.task_id):
        return _confirm_upgrade(window)
    result = data_sync_service.get_task(task.task_id)
    error = str(result.error or result.message) if result else "数据维护失败"
    kind = budget.classify(error)
    budget.observe(RuntimeError(error))
    for dataset in window.datasets:
        record_data_gap(
            dataset=dataset,
            start=window.start,
            end=window.end,
            reason_code=kind.value,
            source=get_settings().data_source,
            retryable=retryable(kind),
        )
    if kind in {DataSourceErrorKind.AUTH_ERROR, DataSourceErrorKind.PERMISSION_DENIED}:
        return f"{kind.value}: {error}"
    if retryable(kind):
        return f"{kind.value}: {error}"
    return "skip"


def _confirm_upgrade(window: BackfillWindow) -> str:
    """Report an upgrade window from the stored rows, not just the task success.

    A ``None`` return means nothing to verify (the task's own success stands).
    Otherwise the still-NULL limit rows are re-read from disk: if any remain the
    ``daily_bars`` field gap is recorded as a non-retryable, visible limitation
    (so natural no-band days are not re-grabbed forever) and the window reports
    the shortfall rather than "ok".  A genuine repair resolves the gap.
    """
    if window.phase != "upgrade":
        for dataset in window.datasets:
            _resolve_gap(dataset, window)
        return "ok"
    sessions = sorted(trading_sessions(calendar, window.start, window.end))
    remaining = _days_missing_limit_fields(sessions)
    if remaining:
        from quantide.service.data_gaps import record_data_gap

        record_data_gap(
            dataset="daily_bars",
            start=window.start,
            end=window.end,
            reason_code="limit_fields_unavailable",
            source=get_settings().data_source,
            retryable=False,
        )
        return f"limit_fields_unavailable: {len(remaining)} 个交易日涨跌停字段仍为空"
    _resolve_gap("daily_bars", window)
    return "ok"


def _resolve_gap(dataset: str, window: BackfillWindow) -> None:
    from quantide.service.data_gaps import resolve_data_gap

    resolve_data_gap(dataset=dataset, start=window.start, end=window.end)


def _trigger_factor_refresh() -> None:
    try:
        from quantide.service.factor_tracking import trigger_refresh_all

        trigger_refresh_all()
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


def snapshot_accounts() -> str:
    """Persist actual account state, including empty portfolios and pending cancels."""
    from quantide.service.registry import BrokerRegistry

    registry = BrokerRegistry()
    count = 0
    for item in registry.list():
        broker = registry.get(item["kind"], item["id"])
        on_day_close = getattr(broker, "on_day_close", None)
        if callable(on_day_close):
            asyncio.run(on_day_close())
            count += 1
    return f"已保存 {count} 个账户的日终快照"


def snapshot_market() -> str:
    """Persist the last received market snapshot; absence is an explicit failure."""
    from quantide.service.quote_monitor import quote_monitor

    rows = quote_monitor.snapshot(limit=10000)
    if not rows:
        raise RuntimeError("未收到行情，无法生成行情快照")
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
