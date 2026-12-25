"""数据同步服务：阶段编排、断点续传、并发互斥。

与旧版 ``data_market`` 页面的差异：

* 任务**持久化**在 SQLite（``data_sync_tasks``）→ 进程重启后可恢复；
* **阶段化**：日历 → 证券列表 → 日线 → 市值 → 指数日线 → 指数成分；
* **按月批量**抓取（Tushare ``daily`` 支持区间查询）→ 比逐日快一个数量级；
* **单实例互斥**：同一数据集不并发同步；
* 指数成分**逐期**抓取（``index_weight`` 区间查询有 7000 行上限）。
"""

from __future__ import annotations

import datetime
import inspect
import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from loguru import logger

from quantide.core.market_time import market_now
from quantide.core.message import msg_hub
from quantide.data.coverage import trading_sessions
from quantide.data.fetchers.budget import (
    BATCH_FATAL_KINDS,
    SOURCE_ERROR_LABELS,
    DataSourceErrorKind,
    SourceSyncError,
    fatal_for_batch,
    primary_error_kind,
    source_error_kind,
)
from quantide.data.models.sync_task import (
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    SYNC_STAGES,
    DataSyncTask,
)
from quantide.data.sqlite import db
from quantide.service.minute_backfill import (
    MINUTE_HISTORY_READY_TIME as MINUTE_HISTORY_READY_TIME,
)
from quantide.service.minute_backfill import (
    MINUTE_HISTORY_START as MINUTE_HISTORY_START,
)
from quantide.service.minute_backfill import (
    MinuteBackfill,
)
from quantide.service.minute_backfill import (
    _minute_history_end as _minute_history_end,
)

#: 同步进度主题
SYNC_PROGRESS_TOPIC = "data_sync_progress"
#: High-level daily maintenance completion event for downstream consumers.
DATA_SYNC_COMPLETED_TOPIC = "data_sync_completed"

_BACKGROUND_PRIORITY_LOCK = threading.Lock()
_BACKGROUND_PRIORITY_APPLIED = False


def _lower_background_priority(increment: int = 5) -> bool:
    """Best-effort lower priority for the dedicated background sync worker.

    The service runs scheduled synchronization in a background thread. POSIX
    ``nice`` is process-scoped on some platforms, so apply it once and never
    accumulate a larger penalty on every retry. Failure to change priority must
    not make a data task fail. Windows has no portable equivalent here.
    """
    global _BACKGROUND_PRIORITY_APPLIED
    if os.name == "nt":
        return False
    with _BACKGROUND_PRIORITY_LOCK:
        if _BACKGROUND_PRIORITY_APPLIED:
            return True
        try:
            os.nice(increment)
        except (AttributeError, OSError):
            return False
        _BACKGROUND_PRIORITY_APPLIED = True
        return True


@dataclass
class SyncParams:
    """同步参数。"""

    start_date: datetime.date
    end_date: datetime.date
    index_codes: list[str] = field(default_factory=list)
    include_minute: bool = True
    minute_frequency: str = "30"
    minute_assets: list[str] = field(default_factory=list)
    minute_exchanges: list[str] = field(default_factory=list)
    #: Run only these stages (``SYNC_STAGES`` order); empty means the full pipeline.
    #: A minute-only job must not depend on daily/daily_basic publication.
    stages: list[str] = field(default_factory=list)
    #: Existing sessions whose auxiliary daily fields must be re-fetched.  The
    #: daily store skips stored dates, so a source upgrade would otherwise never
    #: fill ``up_limit``/``down_limit`` on rows that already exist.
    daily_refetch_dates: list[datetime.date] = field(default_factory=list)
    #: Entry point that created the task (e.g. the jobs-page one-off minute backfill).
    origin: str = ""
    #: Owning provider when a switch/append sync task runs for an extension provider.
    provider_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "index_codes": list(self.index_codes),
            "include_minute": self.include_minute,
            "minute_frequency": self.minute_frequency,
            "minute_assets": list(self.minute_assets),
            "minute_exchanges": list(self.minute_exchanges),
            "stages": list(self.stages),
            "daily_refetch_dates": [day.isoformat() for day in self.daily_refetch_dates],
            "origin": self.origin,
            "provider_id": self.provider_id,
        }

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> SyncParams:
        """从字典还原。"""
        start = payload.get("start_date")
        end = payload.get("end_date")
        stages = [str(stage) for stage in payload.get("stages") or []]
        refetch = [
            datetime.date.fromisoformat(str(day))
            for day in payload.get("daily_refetch_dates") or []
        ]
        return SyncParams(
            start_date=datetime.date.fromisoformat(str(start)),
            end_date=datetime.date.fromisoformat(str(end)),
            index_codes=list(payload.get("index_codes") or []),
            include_minute=bool(payload.get("include_minute")),
            minute_frequency=str(payload.get("minute_frequency") or "30"),
            minute_assets=list(payload.get("minute_assets") or []),
            minute_exchanges=list(payload.get("minute_exchanges") or []),
            stages=stages,
            daily_refetch_dates=refetch,
            origin=str(payload.get("origin") or ""),
            provider_id=str(payload.get("provider_id") or ""),
        )

    def selected_stages(self) -> tuple[str, ...]:
        """Return the stages this task owns, in canonical execution order."""
        if not self.stages:
            return SYNC_STAGES
        unknown = sorted(set(self.stages) - set(SYNC_STAGES))
        if unknown:
            raise ValueError(f"未知同步阶段: {', '.join(unknown)}")
        wanted = set(self.stages)
        return tuple(stage for stage in SYNC_STAGES if stage in wanted)


def _publish(payload: dict[str, Any]) -> None:
    """广播进度。"""
    try:
        msg_hub.publish(topic=SYNC_PROGRESS_TOPIC, msg_content=payload)
    except Exception:  # pragma: no cover - 消息总线异常不影响同步
        pass


def _daily_boundary(plan: tuple[str, ...], done: list[str]) -> str | None:
    if "daily_bars" not in plan:
        return None
    return next((s for s in reversed(plan) if s != "minute_bars" and s not in done), None)


def _notify_daily_ready(task_id: str, params: SyncParams) -> None:
    """Release close consumers before optional or long-running maintenance."""
    from quantide.service.daily_selection import daily_ready_moment
    from quantide.service.data_readiness import data_readiness_monitor

    try:
        now = daily_ready_moment(market_now(), params.start_date, params.end_date)
        if now and data_readiness_monitor.is_daily_ready(now):
            msg_hub.publish(
                DATA_SYNC_COMPLETED_TOPIC,
                {
                    "task_id": task_id,
                    "stage": "daily_bars",
                    "day": now.date().isoformat(),
                    "completed": True,
                },
            )
    except Exception:
        logger.exception("日线就绪通知失败 task_id={}", task_id)


def _next_daily_start(start: datetime.date) -> datetime.date:
    """Start an append-only daily provider sync after the local last date."""
    from quantide.data.datasets.store import read_daily_bars

    try:
        local = read_daily_bars()
    except Exception:
        return start
    if local is None or local.is_empty():
        return start
    last = local["date"].max()
    if isinstance(last, datetime.datetime):
        last = last.date()
    if isinstance(last, datetime.date):
        return max(start, last + datetime.timedelta(days=1))
    return start


def _run_provider_sync(
    provider_id: str, dataset: str, start: datetime.date, end: datetime.date
) -> None:
    from quantide.service.provider_sync import sync_provider_isolated

    outcome = sync_provider_isolated(
        provider_id,
        start=start.isoformat(),
        end=end.isoformat(),
        datasets=[dataset],
        data_home=None,
    )
    if not outcome.ok:
        raise RuntimeError(
            f"扩展数据源 {provider_id} 同步 {dataset} 失败：{outcome.error or outcome.status}"
        )


class DataSyncService:
    """数据同步编排器（单例）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running_task_id: str | None = None
        self._daily_window: SyncParams | None = None
        self._cancel = threading.Event()

    # ------------------------------------------------------------------
    # 任务持久化
    # ------------------------------------------------------------------
    def _ensure_table(self) -> None:
        if DataSyncTask.__table_name__ in db.tables:
            return
        schema = DataSyncTask.to_db_schema()
        table = db[DataSyncTask.__table_name__]
        table.create(schema, pk=DataSyncTask.__pk__, if_not_exists=True)
        for col, typ in schema.items():
            if typ is str and col not in ("task_id", "status", "stages", "params"):
                table.create_index([col], if_not_exists=True)

    def create_task(self, params: SyncParams) -> DataSyncTask:
        """创建任务（持久化）。"""
        self._ensure_table()
        task = DataSyncTask(
            status=STATUS_PENDING,
            params=json.dumps(params.to_dict(), ensure_ascii=False),
            message="等待执行",
        )
        db[DataSyncTask.__table_name__].insert(task.to_dict(), pk=DataSyncTask.__pk__, replace=True)
        return task

    def get_task(self, task_id: str) -> DataSyncTask | None:
        """读取任务。"""
        self._ensure_table()
        rows = list(db[DataSyncTask.__table_name__].rows_where("task_id = ?", (task_id,)))
        if not rows:
            return None
        row = dict(rows[0])
        return DataSyncTask(
            **{k: v for k, v in row.items() if k in DataSyncTask.__dataclass_fields__}
        )

    def list_tasks(self, limit: int = 20) -> list[DataSyncTask]:
        """列出最近的任务。"""
        self._ensure_table()
        rows = list(
            db[DataSyncTask.__table_name__].rows_where(order_by="created_at desc", limit=limit)
        )
        return [
            DataSyncTask(
                **{k: v for k, v in dict(row).items() if k in DataSyncTask.__dataclass_fields__}
            )
            for row in rows
        ]

    def _update_task(self, task_id: str, **fields: Any) -> None:
        """更新任务状态。"""
        self._ensure_table()
        data = {k: v for k, v in fields.items() if k in DataSyncTask.__dataclass_fields__}
        if "stages" in data and not isinstance(data["stages"], str):
            data["stages"] = json.dumps(data["stages"], ensure_ascii=False)
        if "params" in data and not isinstance(data["params"], str):
            data["params"] = json.dumps(data["params"], ensure_ascii=False)
        db[DataSyncTask.__table_name__].update(task_id, data)

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        """是否有任务在执行。"""
        with self._lock:
            return self._running_task_id is not None

    @property
    def running_task_id(self) -> str | None:
        """Return the task id currently holding the shared runner, if any."""
        with self._lock:
            return self._running_task_id

    def _provider_sync(self, dataset: str, params: SyncParams) -> bool:
        """Route one dataset stage to every enabled extension provider.

        Returns ``True`` when at least one extension provider owns ``dataset``.
        Provider sync runs in its isolated child; append-only datasets start
        after the last locally stored date so converted old rows are untouched.
        """
        from quantide.data.datasets.ownership import provider_owners_for

        owners = provider_owners_for(dataset)  # type: ignore[arg-type]
        if not owners:
            return False
        start = params.start_date
        end = params.end_date
        if dataset == "bars:1d":
            start = _next_daily_start(start)
            if start > end:
                return True
        for provider_id in owners:
            _run_provider_sync(provider_id, dataset, start, end)
        return True

    @staticmethod
    def _builtin_markets(stage: str) -> set[str]:
        from quantide.data.fetchers.capabilities import SOURCE_CAPABILITIES
        from quantide.data.fetchers.registry import get_data_fetcher

        try:
            fetcher = get_data_fetcher()
            active = (
                fetcher.active_sources_for(stage) if hasattr(fetcher, "active_sources_for") else []
            )
        except Exception:
            active = []
        markets: set[str] = set()
        for name in active:
            capability = SOURCE_CAPABILITIES.get(str(name))
            if capability is not None:
                markets.update(capability.exchanges)
        return markets or {"SH", "SZ"}

    def _all_builtin_markets_owned(self, dataset: str, stage: str) -> bool:
        from quantide.data.datasets.ownership import provider_owned_markets

        owned = provider_owned_markets(dataset)  # type: ignore[arg-type]
        if not owned:
            return False
        return self._builtin_markets(stage) <= set(owned)

    def cancel(self, task_id: str | None = None) -> bool:
        """请求取消当前任务。

        A shared service may hold a queued task that belongs to another entry
        point.  Passing ``task_id`` only cancels when that task is the one
        actually running, so one request cannot tear down another's job.
        """
        with self._lock:
            if self._running_task_id is None:
                return False
            if task_id is not None and task_id != self._running_task_id:
                return False
        self._cancel.set()
        return True

    def _claim(self, task_id: str, params: SyncParams, boundary: str | None) -> None:
        self._running_task_id = task_id
        self._daily_window = params if boundary else None
        self._cancel.clear()

    def daily_pending(self, day: datetime.date) -> bool:
        """Hold polling consumers until this task's daily inputs have all landed."""
        window = self._daily_window
        return window is not None and window.start_date <= day <= window.end_date

    def run(self, task_id: str, *, background: bool = False) -> bool:
        """执行一个同步任务（同步调用）。

        Args:
            task_id: 任务 ID。

        Returns:
            bool: 是否成功完成。
        """
        if background:
            _lower_background_priority()
        task = self.get_task(task_id)
        if task is None:
            return False
        params = SyncParams.from_dict(task.to_params())
        done_stages = task.stage_list()
        try:
            plan = params.selected_stages()
        except ValueError as exc:
            self._update_task(task_id, status=STATUS_FAILED, error=str(exc), message="任务阶段无效")
            return False

        with self._lock:
            if self._running_task_id is not None:
                logger.warning("已有同步任务在执行，跳过本次启动")
                self._update_task(
                    task_id,
                    status=STATUS_FAILED,
                    error="已有同步任务在执行",
                    message="已有同步任务在执行",
                )
                return False
            boundary = _daily_boundary(plan, done_stages)
            self._claim(task_id, params, boundary)

        self._update_task(
            task_id,
            status=STATUS_RUNNING,
            started_at=datetime.datetime.now(),
            error="",
            message="开始同步",
        )
        try:
            for index, stage in enumerate(plan):
                if self._cancel.is_set():
                    self._update_task(task_id, status=STATUS_CANCELLED, message="已取消")
                    return False
                if stage in done_stages:
                    continue
                percent = int(index * 100 / len(plan))
                self._update_task(task_id, progress=percent, message=f"正在同步 {stage}...")
                _publish(
                    {
                        "task_id": task_id,
                        "stage": stage,
                        "progress": percent,
                        "message": f"正在同步 {stage}...",
                    }
                )
                try:
                    self._invoke_stage(stage, params, task_id)
                except Exception as exc:
                    # Log only the classification, never the provider text or the
                    # chained exception: vendor messages can embed a raw token.
                    logger.error(
                        "同步阶段失败: task_id={} stage={} kind={}",
                        task_id,
                        stage,
                        source_error_kind(exc).value,
                    )
                    self._update_task(
                        task_id,
                        status=STATUS_FAILED,
                        error=str(exc),
                        message=f"{stage} 失败",
                    )
                    _publish(
                        {
                            "task_id": task_id,
                            "stage": stage,
                            "progress": percent,
                            "error": str(exc),
                            "message": f"{stage} 失败",
                        }
                    )
                    return False
                if self._cancel.is_set():
                    self._update_task(task_id, status=STATUS_CANCELLED, message="已取消")
                    return False
                done_stages.append(stage)
                self._update_task(
                    task_id, stages=done_stages, progress=int((index + 1) * 100 / len(plan))
                )
                if stage == boundary:
                    self._daily_window = None
                    _notify_daily_ready(task_id, params)

            self._update_task(
                task_id,
                status=STATUS_DONE,
                progress=100,
                message="同步完成",
                finished_at=datetime.datetime.now(),
            )
            _publish(
                {
                    "task_id": task_id,
                    "stage": "done",
                    "progress": 100,
                    "completed": True,
                    "message": "同步完成",
                }
            )
            return True
        finally:
            with self._lock:
                self._daily_window = None
                self._running_task_id = None

    # ------------------------------------------------------------------
    # 各阶段实现
    # ------------------------------------------------------------------
    @staticmethod
    def _accepts_task_id(stage_runner: Callable[..., Any]) -> bool:
        """Keep two-argument monkeypatches and subclasses working."""
        side_effect = getattr(stage_runner, "side_effect", None)
        if callable(side_effect):
            stage_runner = side_effect
        try:
            parameters = inspect.signature(stage_runner).parameters.values()
        except (TypeError, ValueError):
            return True
        positional = [
            parameter
            for parameter in parameters
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        return len(positional) >= 3 or any(
            parameter.kind is inspect.Parameter.VAR_POSITIONAL for parameter in parameters
        )

    def _invoke_stage(self, stage: str, params: SyncParams, task_id: str) -> None:
        runner = self._run_stage
        if self._accepts_task_id(runner):
            runner(stage, params, task_id)
        else:
            runner(stage, params)

    def _run_stage(self, stage: str, params: SyncParams, task_id: str | None = None) -> None:
        """执行单个同步阶段。"""
        if stage == "calendar":
            self._sync_calendar(params)
        elif stage == "stock_list":
            self._sync_stock_list(params)
        elif stage == "daily_bars":
            self._sync_daily_bars(params)
        elif stage == "daily_basic":
            self._sync_daily_basic(params, task_id)
        elif stage == "index_bars":
            self._sync_index_bars(params)
        elif stage == "index_weight":
            self._sync_index_weight(params)
        elif stage == "minute_bars":
            self._sync_minute_bars(params, task_id)
        else:  # pragma: no cover - 未知阶段
            raise ValueError(f"未知同步阶段: {stage}")

    @staticmethod
    def _month_ranges(
        start: datetime.date, end: datetime.date
    ) -> list[tuple[datetime.date, datetime.date]]:
        """把区间按自然月切分（批量抓取用）。"""
        ranges: list[tuple[datetime.date, datetime.date]] = []
        cursor = start.replace(day=1)
        while cursor <= end:
            if cursor.month == 12:
                nxt = cursor.replace(year=cursor.year + 1, month=1)
            else:
                nxt = cursor.replace(month=cursor.month + 1)
            chunk_end = min(nxt - datetime.timedelta(days=1), end)
            ranges.append((max(cursor, start), chunk_end))
            cursor = nxt
        return ranges

    def _sync_calendar(self, params: SyncParams) -> None:
        """同步交易日历。

        必须从配置的 epoch（默认 2015）拉取完整日历再一次性保存；
        如果按本次同步的 ``start_date`` 拉取并覆盖，会把历史日历截断，
        导致 ``day_shift`` 在回测起始日附近算出错误的上一交易日。
        """
        if self._provider_sync("calendar", params):
            return
        from quantide.data.models.calendar import calendar

        calendar.update()

    def _sync_stock_list(self, params: SyncParams) -> None:
        """同步证券主数据。"""
        if self._provider_sync("security_list", params):
            return
        from quantide.data.fetchers.registry import get_data_fetcher
        from quantide.data.models.stocks import stock_list

        fetcher = get_data_fetcher()
        frame = fetcher.fetch_stock_list()
        if frame is None or len(frame) == 0:
            raise RuntimeError("证券列表同步无数据，保留已有数据")
        stock_list.save(frame)

    def _sync_daily_bars(self, params: SyncParams) -> None:
        """同步个股日线（按月批量）。

        ``daily_refetch_dates`` names existing sessions whose auxiliary fields a
        newly enabled source should now provide.  ``daily_bars.fetch`` skips
        dates already stored, so those days are requested explicitly; the store
        upserts the returned rows, replacing the old auxiliary columns.  Such a
        window fetches only its explicit dates.
        """
        from quantide.data.models.daily_bars import daily_bars

        provider_owned = self._provider_sync("bars:1d", params)
        if provider_owned and self._all_builtin_markets_owned("bars:1d", "daily_bars"):
            return
        refetch = sorted(set(params.daily_refetch_dates))
        if refetch and params.selected_stages() == ("daily_bars",):
            # A field-upgrade window only refetches its stored dates explicitly;
            # it never runs the normal missing-date batch fetch.
            self._refetch_daily_dates(daily_bars, refetch)
            return
        for chunk_start, chunk_end in self._month_ranges(params.start_date, params.end_date):
            if self._cancel.is_set():
                return
            daily_bars.fetch(chunk_start, chunk_end)
        if not refetch or self._cancel.is_set():
            return
        self._refetch_daily_dates(daily_bars, refetch)

    @staticmethod
    def _refetch_daily_dates(daily_bars: Any, refetch: list[datetime.date]) -> None:
        """Fetch existing dates explicitly and upsert only the repaired values.

        A source that still returns NULL ``up_limit``/``down_limit`` has not
        repaired that row.  Rather than writing the NULL over a stored value, the
        write is sanitized first: out-of-request dates are dropped, and a limit
        column that is NULL in the response keeps the existing stored value.
        Rows left incomplete are then re-read and recorded by
        :func:`quantide.service.maintenance._confirm_upgrade`; the task itself
        completes so the verification (not a raised exception) decides what is
        resolved versus a visible gap.
        """
        from quantide.service.data_gaps import DataGapStore

        if not refetch:
            return
        active_gaps = {
            (record.start, record.asset)
            for record in DataGapStore().active()
            if record.dataset == "daily_bars" and record.asset
        }
        frame, covered = DataSyncService._prepare_daily_refetch(refetch)
        if frame.empty:
            return
        repaired = _sanitize_refetch_frame(daily_bars, frame, covered)
        if repaired is not None and len(repaired):
            daily_bars.append_data(repaired)
            from quantide.service.data_gaps import resolve_data_gap

            for row in repaired[["date", "asset"]].drop_duplicates().itertuples(index=False):
                day = pd.Timestamp(row.date).date()
                if (day, str(row.asset)) not in active_gaps:
                    continue
                resolve_data_gap(
                    dataset="daily_bars",
                    start=day,
                    end=day,
                    asset=str(row.asset),
                )

    @staticmethod
    def _prepare_daily_refetch(
        refetch: list[datetime.date],
    ) -> tuple[pd.DataFrame, set[datetime.date]]:
        """Fetch and validate an explicit daily-bar refetch before upserting it."""
        from quantide.config.settings import get_data_source
        from quantide.data.coverage import require_date_coverage
        from quantide.data.fetchers.registry import get_data_fetcher
        from quantide.data.models.daily_bars import _invalid_adjustment_rows
        from quantide.service.data_gaps import record_adjustment_gaps

        frame, errors = get_data_fetcher().fetch_bars_ext(refetch)
        other_errors = [error for error in errors if str(error[0]) != "adj_factor"]
        invalid = _invalid_adjustment_rows(frame)
        if other_errors:
            raise RuntimeError(f"日线字段补齐失败: {other_errors}")
        record_adjustment_gaps(invalid.itertuples(index=False), source=get_data_source())
        if not invalid.empty:
            frame = frame.loc[~frame.index.isin(invalid.index)].copy()
        if frame.empty:
            return frame, set()
        covered = {pd.Timestamp(value).date() for value in frame["date"].tolist()}
        require_date_coverage(frame, covered, "daily_bars")
        return frame, covered

    @staticmethod
    def _dataset_available(dataset: str) -> bool:
        """Query the unified multi-source aggregator for dataset support."""
        from quantide.config.settings import get_data_source
        from quantide.data.fetchers.capabilities import supports_dataset
        from quantide.data.fetchers.registry import get_data_fetcher

        fetcher = get_data_fetcher()
        checker = getattr(fetcher, "supports_dataset", None)
        if callable(checker):
            return bool(checker(dataset))
        return supports_dataset(get_data_source(), dataset)

    def _sync_daily_basic(self, params: SyncParams, task_id: str | None = None) -> None:
        """同步市值/换手（按月批量，受限时保留已下载部分）。"""
        from quantide.data.models.calendar import calendar
        from quantide.data.models.daily_basic import daily_basic

        if not self._dataset_available("daily_basic"):
            return
        daily_basic.load()
        available = _missing_or_existing_dates(daily_basic.data)
        chunks = self._month_ranges(params.start_date, params.end_date)
        failures: list[BaseException] = []
        for index, (chunk_start, chunk_end) in enumerate(chunks, start=1):
            if self._cancel.is_set():
                return
            dates = sorted(set(trading_sessions(calendar, chunk_start, chunk_end)) - available)
            failure = _update_daily_basic_month(daily_basic, dates)
            if failure is not None:
                failures.append(failure)
                if _needs_user_action(failure):
                    self._report_stage_progress(task_id, "daily_basic", index, len(chunks))
                    break
            # Only dates the store persisted become "already available"; a
            # failed date must be requested again on the next run.
            available |= _missing_or_existing_dates(daily_basic.data)
            self._report_stage_progress(task_id, "daily_basic", index, len(chunks))
        _raise_month_failures(failures)

    def _report_stage_progress(
        self, task_id: str | None, stage: str, done: int, total: int
    ) -> None:
        """Advance the persisted bar inside a slow stage without skipping its slot."""
        if not task_id or total <= 0:
            return
        slot = 100 / len(SYNC_STAGES)
        offset = SYNC_STAGES.index(stage) * slot
        percent = min(99, int(offset + slot * done / total))
        self._update_task(
            task_id, progress=percent, message=f"正在同步 {stage}（{done}/{total}）..."
        )

    def _sync_index_bars(self, params: SyncParams) -> None:
        """同步指数日线。"""
        if not params.index_codes or not self._dataset_available("index_bars"):
            return
        from quantide.data import get_index_bars_store
        from quantide.data.fetchers.registry import get_data_fetcher

        fetcher = get_data_fetcher()
        frame, errors = fetcher.fetch_index_bars(
            params.index_codes, params.start_date, params.end_date
        )
        if errors:
            raise RuntimeError(f"指数行情同步失败: {errors}")
        if frame is None or len(frame) == 0:
            raise RuntimeError("指数行情同步无数据，保留已有数据")
        store = get_index_bars_store()
        store.append_data(_to_index_bars_frame(frame))

    def _sync_minute_bars(self, params: SyncParams, task_id: str | None = None) -> None:
        """Backfill supported minutes and evict only committed, verified intervals."""
        provider_owned = self._provider_sync("bars:30m", params)
        if provider_owned and self._all_builtin_markets_owned("bars:30m", "minute_bars"):
            return
        if params.include_minute or params.minute_assets:

            def publish(payload: dict[str, Any]) -> None:
                if task_id:
                    payload = {**payload, "task_id": task_id}
                    self._update_task(
                        task_id,
                        progress=int(payload.get("progress") or 0),
                        message=str(payload.get("message") or "正在同步 minute_bars..."),
                    )
                _publish(payload)

            MinuteBackfill(params, self._cancel, publish).run()

    def _sync_index_weight(self, params: SyncParams) -> None:
        """同步指数成分（逐期抓取，绕过 7000 行上限）。"""
        if not params.index_codes or not self._dataset_available("index_weights"):
            return
        from quantide.data import get_index_weight_store
        from quantide.data.fetchers.registry import get_data_fetcher

        fetcher = get_data_fetcher()
        store = get_index_weight_store()
        snapshots = _month_end_snapshots(params.start_date, params.end_date)
        if not snapshots:
            return
        frame, errors = fetcher.fetch_index_weights(params.index_codes, snapshots)
        if errors:
            raise RuntimeError(f"指数成分同步失败: {errors}")
        if frame is None or len(frame) == 0:
            return
        store.append_data(frame)


def _missing_or_existing_dates(data: Any) -> set[datetime.date]:
    """Return the dates already stored, tolerating a store that is not created yet."""
    if data.is_empty():
        return set()
    return set(data["date"].to_list())


_LIMIT_FIELD_COLUMNS = ("up_limit", "down_limit")


def _sanitize_refetch_frame(daily_bars: Any, frame: Any, allowed: set[datetime.date]) -> Any:
    """Constrain a refetch frame to the request and preserve existing values.

    * ``date`` and ``asset`` are required identity columns; without them the
      write cannot be scoped, so an incomplete schema is rejected (nothing is
      persisted);
    * dates outside ``allowed`` are always dropped, even when a limit column is
      absent from the response — a wider response must never write sessions the
      planner did not ask for;
    * a missing or NULL ``up_limit``/``down_limit`` keeps the stored value, so a
      transient/partial response neither overwrites a valid limit nor invents a
      column out of nothing.
    """
    import pandas as pd

    if frame is None or len(frame) == 0:
        return frame
    missing_identity = [name for name in ("date", "asset") if name not in frame.columns]
    if missing_identity:
        raise ValueError(f"字段补齐响应缺少标识列: {', '.join(missing_identity)}")
    result = frame.copy()
    date_dtype = result["date"].dtype
    result["_day"] = pd.to_datetime(result["date"], errors="coerce").dt.date
    result = result[result["_day"].isin(allowed)].drop(columns="_day").reset_index(drop=True)
    if len(result) == 0:
        return result
    result = result.assign(date=pd.to_datetime(result["date"]).dt.date)
    stored = _stored_limit_frame(daily_bars, allowed)
    result = _fill_absent_limit_columns(result, stored)
    if stored is not None and _null_limit_rows(result):
        result = _backfill_null_limits(result, stored)
    return result.assign(date=result["date"].astype(date_dtype))


def _fill_absent_limit_columns(result: Any, stored: Any) -> Any:
    """Add any missing limit column from stored values, or reject the response."""
    absent = [name for name in _LIMIT_FIELD_COLUMNS if name not in result.columns]
    if not absent:
        return result
    if stored is None or not set(absent).issubset(stored.columns):
        raise ValueError(f"字段补齐响应缺少必需列且无现存值: {', '.join(absent)}")
    for name in absent:
        result[name] = (
            result[["date", "asset"]]
            .merge(stored[["date", "asset", name]], on=["date", "asset"], how="left")[name]
            .to_numpy()
        )
        if result[name].isna().any():
            raise ValueError(f"字段补齐响应缺少 {name} 且部分标的/交易日无现存值")
    return result


def _backfill_null_limits(result: Any, stored: Any) -> Any:
    """Replace NULL limit values with the stored value for the same (date, asset)."""
    fill = stored[["date", "asset", *_LIMIT_FIELD_COLUMNS]]
    merged = result.merge(fill, on=["date", "asset"], how="left", suffixes=("", "_stored"))
    for name in _LIMIT_FIELD_COLUMNS:
        stored_column = f"{name}_stored"
        if stored_column not in merged.columns:
            continue
        merged[name] = merged[name].where(merged[name].notna(), merged[stored_column])
        merged = merged.drop(columns=stored_column)
    return merged


def _stored_limit_frame(daily_bars: Any, allowed: set[datetime.date]) -> Any:
    """Return the stored rows for the requested window, or None when empty."""
    import pandas as pd

    existing = daily_bars.get(start=min(allowed), end=max(allowed), eager_mode=True)
    if existing is None or existing.is_empty():
        return None
    stored = existing.to_pandas()
    return stored.assign(date=pd.to_datetime(stored["date"]).dt.date)


def _null_limit_rows(frame: Any) -> int:
    """Count returned rows whose up_limit or down_limit is still NULL."""
    if frame is None or len(frame) == 0:
        return 0
    columns = set(frame.columns) if hasattr(frame, "columns") else set()
    checked = [name for name in _LIMIT_FIELD_COLUMNS if name in columns]
    if not checked:
        return 0
    import pandas as pd

    missing = pd.Series(False, index=range(len(frame)))
    for name in checked:
        missing = missing | pd.isna(frame[name].to_numpy())
    return int(missing.sum())


def _update_daily_basic_month(store: Any, dates: list[datetime.date]) -> BaseException | None:
    """Fetch one month, returning its structured failure instead of aborting."""
    if not dates:
        return None
    try:
        store.update(dates=dates)
    except Exception as exc:
        # The model persisted the days that succeeded; later months may still work.
        logger.warning(
            "daily_basic {}~{} 未完成（{}）",
            dates[0],
            dates[-1],
            source_error_kind(exc).value,
        )
        return exc
    return None


def _needs_user_action(failure: BaseException) -> bool:
    """Credential, permission and hard-quota failures repeat for every month."""
    kind = getattr(failure, "kind", None)
    if isinstance(kind, DataSourceErrorKind):
        return kind in BATCH_FATAL_KINDS
    return fatal_for_batch(failure)


def _raise_month_failures(failures: list[BaseException]) -> None:
    """Raise one structured summary; the wizard shows this line verbatim."""
    if not failures:
        return
    first = failures[0]
    if isinstance(first, SourceSyncError):
        summary = str(first)
    else:
        label = SOURCE_ERROR_LABELS[source_error_kind(first)]
        summary = f"daily_basic 未完成（{label}）"
    if len(failures) > 1:
        summary = f"{summary}（另有 {len(failures) - 1} 个月份未完成）"
    kind = primary_error_kind([source_error_kind(failure) for failure in failures])
    raise SourceSyncError(summary, kind=kind)


def _to_minute_bars_frame(frame: Any) -> Any:
    """把分钟线转成存储字段（date 保留时分，单位：手/千元）。"""
    import polars as pl

    out = frame if isinstance(frame, pl.DataFrame) else pl.from_pandas(frame)
    if "date" in out.columns:
        out = out.with_columns(pl.col("date").cast(pl.Datetime("ms")))
    cols = ["date", "asset", "open", "high", "low", "close", "volume", "amount"]
    for col in cols:
        if col not in out.columns:
            out = out.with_columns(pl.lit(None).alias(col))
    return out.select(cols)


def _to_index_bars_frame(frame: Any) -> Any:
    """把指数日线转成存储层字段（sector_id 作为指数代码）。"""
    import polars as pl

    if isinstance(frame, pl.DataFrame):
        out = frame
    else:
        out = pl.from_pandas(frame)
    if "index_code" in out.columns and "sector_id" not in out.columns:
        out = out.rename({"index_code": "sector_id"})
    if "date" in out.columns:
        out = out.with_columns(pl.col("date").cast(pl.Date))
    return out


def _month_end_snapshots(start: datetime.date, end: datetime.date) -> list[datetime.date]:
    """列出区间内每个自然月的月末（成分快照日候选）。"""
    from quantide.data.models.calendar import calendar

    try:
        frames = calendar.get_frames(
            start, end, __import__("quantide.core.enums", fromlist=["FrameType"]).FrameType.MONTH
        )
    except Exception:  # pragma: no cover - 日历不可用
        frames = []
    return [f for f in frames if isinstance(f, datetime.date) and start <= f <= end]


#: 全局单例
data_sync_service = DataSyncService()
