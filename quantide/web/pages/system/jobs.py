"""系统设置 - 数据同步

提供定时任务的可视化管理，包括查看任务列表、启用/禁用任务、
手动触发执行、查看最近执行结果。
"""

from __future__ import annotations

import asyncio
import datetime
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import fasthtml.common as fh
from apscheduler.triggers.cron import CronTrigger
from fasthtml.common import *
from fasthtml.common import (
    H2,
    A,
    Div,
    Form,
    P,
    RedirectResponse,
    Span,
    Thead,
    Tr,
)
from loguru import logger
from monsterui.all import *
from monsterui.all import (
    H3,
    H4,
    Button,
    Table,
    Tbody,
    Td,
    Th,
    UkIcon,
)
from starlette.requests import Request

from quantide.config.settings import get_timezone
from quantide.core.message import msg_hub
from quantide.core.scheduler import scheduler
from quantide.data.models.calendar import calendar as trade_calendar
from quantide.data.models.stocks import stock_list
from quantide.data.sqlite import db
from quantide.service import maintenance
from quantide.service.data_sync import DATA_SYNC_COMPLETED_TOPIC
from quantide.web.application import fast_app
from quantide.web.components.baostock_usage import minute30_background_notice
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.system._auth import require_admin
from quantide.web.theme import PRIMARY_COLOR, AppTheme

# 定义子路由应用
system_jobs_app, rt = fast_app(hdrs=AppTheme.headers())


# ========== 预置任务定义 ==========

PREDEFINED_JOBS: dict[str, dict[str, Any]] = {
    "daily_bars_sync": {
        "name": "行情数据维护",
        "cron": "35 17,18 * * 1-5",  # 收盘后 17:35/18:35，周一到周五
        "description": "统一补齐日线、30 分钟、市值、指数与成分（17:35 主跑，18:35 重试）",
        "tooltip": (
            "每个交易日收盘后（17:35 主跑，18:35 补跑一次）自动把本地缺的行情数据补齐，"
            "包括日线、30 分钟线、市值、指数及成分。先补最近缺的，再往前补历史缺口。"
            "策略回测和因子计算都依赖这些数据。"
        ),
        "enabled": True,
    },
    "stock_list_sync": {
        "name": "股票列表同步",
        "cron": "0 16 * * *",  # 每天 16:00
        "description": "更新证券列表（上市/退市）",
        "tooltip": "每天 16:00 更新证券列表（新上市、退市）。",
        "enabled": True,
    },
    "calendar_sync": {
        "name": "交易日历同步",
        "cron": "0 9 * * 1",  # 每周一 09:00
        "description": "更新节假日和调休数据",
        "tooltip": "每周一 09:00 更新节假日和调休安排。",
        "enabled": True,
    },
    "daily_snapshot": {
        "name": "资产快照",
        "cron": "5 15 * * 1-5",  # 每天 15:05，周一到周五
        "description": "记录当天收盘持仓和资产",
        "tooltip": (
            "每个交易日 15:05 记录各仿真账户当天收盘时的持仓和资产，用于计算收益曲线和历史对账。"
        ),
        "enabled": True,
    },
    "market_snapshot": {
        "name": "行情快照",
        "cron": "*/5 9-15 * * 1-5",  # 每5分钟，9点到15点，周一到周五
        "description": "记录最新行情数据",
        "enabled": True,
    },
}

#: Internal tasks whose state is shown elsewhere; never listed on the jobs page.
HIDDEN_JOB_IDS = frozenset({"market_snapshot"})

#: Job names stored in older history rows, mapped to the current display name.
LEGACY_JOB_NAMES = {
    "每日数据维护": "行情数据维护",
    "日终快照": "资产快照",
}

#: Tooltip for the all-market 30-minute backfill row.
MINUTE30_TOOLTIP = (
    "初始化完成后自动在后台补齐全部沪深股票最近一年的 30 分钟线，"
    "如中途中断可在此继续；日常更新由「行情数据维护」负责。"
)


JOB_SETTINGS_TABLE = "job_settings"


# ========== 任务历史记录模型 ==========


@dataclass
class JobHistoryRecord:
    """任务执行记录"""

    __table_name__ = "job_history"
    __pk__ = "id"
    __indexes__ = (["job_id", "executed_at"], False)

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    job_id: str = ""
    job_name: str = ""
    executed_at: datetime.datetime = field(default_factory=datetime.datetime.now)
    status: str = "success"  # success, partial, blocked, skipped, error
    message: str = ""
    duration_ms: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobHistoryRecord:
        """从字典创建实例"""
        executed_at = data.get("executed_at", datetime.datetime.now())
        if isinstance(executed_at, str):
            executed_at = datetime.datetime.fromisoformat(executed_at)
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            job_id=data.get("job_id", ""),
            job_name=data.get("job_name", ""),
            executed_at=executed_at,
            status=data.get("status", "success"),
            message=data.get("message", ""),
            duration_ms=data.get("duration_ms", 0),
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为字典"""
        return {
            "id": self.id,
            "job_id": self.job_id,
            "job_name": self.job_name,
            "executed_at": self.executed_at.isoformat()
            if isinstance(self.executed_at, datetime.datetime)
            else self.executed_at,
            "status": self.status,
            "message": self.message,
            "duration_ms": self.duration_ms,
        }


def _init_job_history_table() -> None:
    """初始化任务历史记录表"""
    if "job_history" not in db.table_names():
        db["job_history"].create(
            {
                "id": str,
                "job_id": str,
                "job_name": str,
                "executed_at": str,
                "status": str,
                "message": str,
                "duration_ms": int,
            },
            pk="id",
        )
        logger.info("Created job_history table")


def _init_job_settings_table() -> None:
    """初始化任务配置表"""
    if JOB_SETTINGS_TABLE not in db.table_names():
        db[JOB_SETTINGS_TABLE].create(
            {
                "job_id": str,
                "enabled": int,
                "updated_at": str,
            },
            pk="job_id",
        )
        logger.info("Created job_settings table")


def _load_persisted_job_enabled_state() -> dict[str, bool]:
    """从数据库加载任务启用状态"""
    _init_job_settings_table()
    rows = list(db[JOB_SETTINGS_TABLE].rows)
    return {str(row["job_id"]): bool(int(row["enabled"])) for row in rows}


def _save_job_enabled_state(job_id: str, enabled: bool) -> None:
    """持久化任务启用状态"""
    _init_job_settings_table()
    db[JOB_SETTINGS_TABLE].upsert(
        {
            "job_id": job_id,
            "enabled": int(bool(enabled)),
            "updated_at": datetime.datetime.now().isoformat(),
        },
        pk="job_id",
    )


def _save_job_history(
    job_id: str,
    job_name: str,
    status: str,
    message: str = "",
    duration_ms: int = 0,
) -> None:
    """保存任务执行记录"""
    record = JobHistoryRecord(
        job_id=job_id,
        job_name=job_name,
        status=status,
        message=message,
        duration_ms=duration_ms,
    )
    db["job_history"].insert(record.to_dict())


def _get_job_history(job_id: str, limit: int = 5) -> list[JobHistoryRecord]:
    """获取任务最近执行记录；内部任务的记录不在页面上展示。"""
    if job_id in HIDDEN_JOB_IDS:
        return []
    _init_job_history_table()
    records = list(
        db["job_history"].rows_where(
            "job_id = ?",
            [job_id],
            order_by="executed_at desc",
            limit=limit,
        )
    )
    return [_with_display_name(JobHistoryRecord.from_dict(dict(r))) for r in records]


def _get_all_job_history(limit: int = 20) -> list[JobHistoryRecord]:
    """获取所有任务最近执行记录"""
    _init_job_history_table()
    records = list(
        db["job_history"].rows_where(
            order_by="executed_at desc",
            limit=limit,
        )
    )
    visible = [r for r in records if str(r["job_id"]) not in HIDDEN_JOB_IDS]
    return [_with_display_name(JobHistoryRecord.from_dict(dict(r))) for r in visible]


#: Tag stored in a ``data_sync_tasks.params`` payload for the jobs-page one-off run.
MINUTE30_ORIGIN = "minute30_one_off"


def _display_job_name(job_id: str, job_name: str) -> str:
    """Map a history row's stored job name to the current display name, without writing."""
    job_def = PREDEFINED_JOBS.get(job_id)
    if job_def and job_def.get("name"):
        return str(job_def["name"])
    return LEGACY_JOB_NAMES.get(job_name, job_name)


def _with_display_name(record: JobHistoryRecord) -> JobHistoryRecord:
    record.job_name = _display_job_name(record.job_id, record.job_name)
    return record


def _parse_task_time(value: Any) -> datetime.datetime | None:
    if isinstance(value, datetime.datetime):
        return value
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _latest_minute30_oneoff_task() -> dict[str, Any] | None:
    """Read the newest persisted one-off minute30 task; missing table means never run."""
    from quantide.data.models.sync_task import DataSyncTask

    table_name = DataSyncTask.__table_name__
    try:
        if table_name not in db.table_names():
            return None
        rows = list(
            db[table_name].rows_where(
                "json_extract(params, '$.origin') = ?",
                [MINUTE30_ORIGIN],
                order_by="created_at desc",
                limit=1,
            )
        )
    except Exception:
        logger.exception("读取 30 分钟线一次性同步状态失败")
        return None
    return dict(rows[0]) if rows else None


def _minute30_completion() -> tuple[bool, datetime.datetime | None]:
    """Whether the one-off all-market 30-minute sync finished, and when.

    The durable ``data_sync_tasks`` row is the source of truth so a restart
    does not bring the action back.  An active run keeps the current display
    (button plus progress notice); a failed or interrupted one stays retryable.
    """
    from quantide.web.pages import wizard_state

    if wizard_state._sync_status.get("minute30_running"):
        return False, None
    task = _latest_minute30_oneoff_task()
    if not task or str(task.get("status") or "") != "done":
        return False, None
    return True, _parse_task_time(task.get("finished_at"))


def _job_progress_detail(job_id: str) -> Any:
    """Render durable progress for a running data task."""
    if job_id != "minute30":
        return Span()
    task = _latest_minute30_oneoff_task()
    if not task:
        return Span()
    status = str(task.get("status") or "")
    progress = max(0, min(100, int(task.get("progress") or 0)))
    message = str(task.get("message") or "")
    return Div(
        P(f"本次进度：{progress}% · {message or status}", cls="text-sm text-gray-600"),
        Div(
            Div(style=f"width:{progress}%", cls="h-2 rounded bg-green-500"),
            cls="h-2 rounded bg-gray-200 overflow-hidden",
        ),
        data_job_progress="minute30",
        hx_get=f"/progress/{job_id}",
        hx_trigger="every 2s",
        hx_swap="outerHTML",
        cls="mb-4",
    )


# ========== 任务执行函数 ==========


# The scheduler and the manual actions share one dispatch and one history write.
JOB_FUNCTIONS: dict[str, Callable[[], Any]] = {
    "daily_bars_sync": lambda: maintenance.maintain_data(),
    "stock_list_sync": lambda: stock_list.update(),
    "calendar_sync": lambda: trade_calendar.update(),
    "daily_snapshot": lambda: maintenance.snapshot_accounts(),
    "market_snapshot": lambda: maintenance.snapshot_market(),
}
_JOB_LOCKS = {job_id: threading.Lock() for job_id in PREDEFINED_JOBS}


def _run_scheduled(job_id: str) -> None:
    try:
        _run_job_now(job_id)
    except Exception:
        logger.exception("定时执行失败：{}", job_id)


# ========== 任务状态管理 ==========

_job_enabled_state: dict[str, bool] = {}


def _ensure_scheduler_started() -> None:
    if not scheduler._is_running:
        scheduler.init()
        scheduler.start()


def _scheduler_timezone() -> Any:
    """Return the effective market timezone the scheduler was configured with."""
    return getattr(scheduler.scheduler, "timezone", None) or get_timezone()


def _register_predefined_job(job_id: str) -> None:
    job_def = PREDEFINED_JOBS.get(job_id)
    if not job_def or job_id not in JOB_FUNCTIONS:
        return
    # ``CronTrigger`` defaults to the *host* timezone. Without the explicit
    # market timezone a UTC host fires every crontab field hours late even
    # though the scheduler object itself is configured for Shanghai.
    trigger = CronTrigger.from_crontab(job_def["cron"], timezone=_scheduler_timezone())
    scheduler.add_job(
        _run_scheduled,
        args=[job_id],
        trigger=trigger,
        id=job_id,
        name=job_def["name"],
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=None,
        max_instances=1,
    )


def _init_scheduler_jobs(*, catch_up: bool = True) -> None:
    """初始化调度器任务.

    ``catch_up`` schedules the one-shot startup maintenance pass that fills any
    gaps left by downtime.  A first-install completion calls this with
    ``catch_up=False``: it has just run the full pipeline, so an immediate extra
    pass would only duplicate work, and it must still register the same recurring
    schedule a normal boot does.
    """
    _init_job_history_table()
    _job_enabled_state.update(_load_persisted_job_enabled_state())

    _ensure_scheduler_started()

    # 注册预置任务
    for job_id, job_def in PREDEFINED_JOBS.items():
        # 检查是否已经有这个任务
        existing_job = scheduler.scheduler.get_job(job_id)

        # 获取启用状态（从状态字典或默认值）
        enabled = _job_enabled_state.get(job_id, job_def["enabled"])

        if existing_job:
            # 更新任务状态
            if enabled and not existing_job.next_run_time:
                scheduler.scheduler.resume_job(job_id)
            elif not enabled and existing_job.next_run_time:
                scheduler.scheduler.pause_job(job_id)
        elif enabled:
            _register_predefined_job(job_id)

    if catch_up and _job_enabled_state.get("daily_bars_sync", True):
        scheduler.add_job(
            _run_scheduled,
            "date",
            args=["daily_bars_sync"],
            id="data_maintenance_startup",
            replace_existing=True,
            misfire_grace_time=None,
        )


def _toggle_job(job_id: str, enabled: bool) -> None:
    """启用/禁用任务"""
    _job_enabled_state[job_id] = enabled
    _save_job_enabled_state(job_id, enabled)

    if enabled:
        _ensure_scheduler_started()
    sched_obj = getattr(scheduler, "scheduler", None)
    job = sched_obj.get_job(job_id) if sched_obj is not None else None
    if sched_obj is not None and job is not None:
        if enabled:
            sched_obj.resume_job(job_id)
        else:
            sched_obj.pause_job(job_id)
    elif enabled:
        _register_predefined_job(job_id)


def _run_job_now(job_id: str) -> str:
    """Run one known operation, never overlap it or log a failure as a success.

    A ``SkippedJob`` result means the pass had nothing to do (for example a
    market snapshot outside trading hours): it logs one line and writes no
    history row at all, so internal skips never show up as failures.
    """
    name = PREDEFINED_JOBS[job_id]["name"]
    lock = _JOB_LOCKS[job_id]
    if not lock.acquire(blocking=False):
        return f"{name}正在执行，请勿重复提交。"
    start = time.monotonic()
    status, message = "success", "更新完成"
    skipped = False
    try:
        result = JOB_FUNCTIONS[job_id]()
        if isinstance(result, maintenance.SkippedJob):
            skipped, status, message = True, "skipped", result.message
        elif isinstance(result, maintenance.MaintenanceResult):
            message = str(result)
            status = {
                "completed": "success",
                "partial": "partial",
                "blocked": "blocked",
                "failed": "error",
                "skipped": "skipped",
            }.get(result.status, "error")
        elif isinstance(result, str) and result:
            message = result
    except Exception as exc:
        status, message = "error", str(exc)
        raise
    finally:
        lock.release()
        if job_id == "daily_bars_sync" and not skipped:
            msg_hub.publish(
                DATA_SYNC_COMPLETED_TOPIC,
                {
                    "job_id": job_id,
                    "status": status,
                    "completed": status in {"success", "partial"},
                    "message": message,
                    "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
                },
            )
        if skipped:
            logger.info("任务 {} 跳过本次执行：{}", job_id, message)
        else:
            _save_job_history(job_id, name, status, message, int((time.monotonic() - start) * 1000))
    return f"{name}：{message}"


def _get_job_status(job_id: str) -> dict[str, Any]:
    """获取任务状态"""
    if job_id == "minute30":
        task = _latest_minute30_oneoff_task() or {}
        task_status = str(task.get("status") or "")
        return {
            "id": job_id,
            "name": "沪深 30 分钟线",
            "cron": "后台任务",
            "description": MINUTE30_TOOLTIP,
            "tooltip": MINUTE30_TOOLTIP,
            "enabled": True,
            "running": task_status in {"pending", "running"},
            "has_scheduler_job": False,
            "next_run": None,
            "last_run": None,
        }
    sched_obj = getattr(scheduler, "scheduler", None)
    job = sched_obj.get_job(job_id) if sched_obj is not None else None
    job_def = PREDEFINED_JOBS.get(job_id, {})
    enabled = _job_enabled_state.get(job_id, job_def.get("enabled", True))

    history = _get_job_history(job_id, limit=1)
    last_run = history[0] if history else None

    return {
        "id": job_id,
        "name": job_def.get("name", job_id),
        "cron": job_def.get("cron", ""),
        "description": job_def.get("description", ""),
        "tooltip": job_def.get("tooltip", ""),
        "enabled": enabled,
        "running": bool(_JOB_LOCKS.get(job_id) and _JOB_LOCKS[job_id].locked()),
        "has_scheduler_job": job is not None,
        "next_run": job.next_run_time.isoformat() if job and job.next_run_time else None,
        "last_run": last_run,
    }


def _format_cron(cron: str) -> str:
    """将 cron 表达式格式化为可读文本"""
    if cron == "35 17,18 * * 1-5":
        return "周一至周五 17:35、18:35"
    if cron == "*/5 9-15 * * 1-5":
        return "周一至周五 9–15 时，每 5 分钟"
    parts = cron.split()
    if len(parts) == 5:
        minute, hour, day, month, dow = parts
        if dow == "1-5" and day == "*" and month == "*":
            return f"每天 {hour}:{minute.zfill(2)} (周一至周五)"
        elif dow == "*":
            return f"每天 {hour}:{minute.zfill(2)}"
        elif dow == "1":
            return f"每周一 {hour}:{minute.zfill(2)}"
        elif "*/" in cron:
            return f"每{cron.split('/')[1]}分钟"
    return cron


# ========== UI 组件 ==========


def _build_job_status_badge(enabled: bool, *, running: bool = False) -> Span:
    """构建状态徽章"""
    if running:
        return Span("运行中", cls="text-blue-600 font-medium")
    if enabled:
        return Span("等待调度", cls="text-green-600 font-medium")
    return Span("已停止", cls="text-red-600 font-medium")


def _build_status_dot(enabled: bool) -> str:
    """构建状态圆点"""
    if enabled:
        return "🟢"
    return "🔴"


def _build_history_table(history: list[JobHistoryRecord]) -> Table:
    """构建历史记录表格"""
    status_labels = {
        "success": ("✅", "成功", "text-green-600"),
        "partial": ("⚠️", "部分完成", "text-amber-600"),
        "blocked": ("⛔", "已阻断", "text-amber-700"),
        "skipped": ("⏭️", "跳过", "text-gray-600"),
        "error": ("❌", "失败", "text-red-600"),
    }
    rows = []
    for record in history:
        status_icon, status_label, status_cls = status_labels.get(
            record.status, ("❌", "失败", "text-red-600")
        )
        rows.append(
            Tr(
                Td(record.executed_at.strftime("%Y-%m-%d %H:%M:%S"), cls="px-4 py-2 text-sm"),
                Td(
                    Span(
                        f"{status_icon} {status_label}",
                        cls=status_cls,
                    ),
                    cls="px-4 py-2 text-sm",
                ),
                Td(record.message or "-", cls="px-4 py-2 text-sm text-gray-500"),
                cls="hover:bg-gray-50",
            )
        )

    if not rows:
        rows.append(Tr(Td("暂无执行记录", colspan="3", cls="px-4 py-4 text-center text-gray-500")))

    return Table(
        Thead(
            Tr(
                Th(
                    "执行时间",
                    cls="px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th(
                    "执行结果",
                    cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th("说明", cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase"),
            )
        ),
        Tbody(*rows),
        cls="min-w-full divide-y divide-gray-200",
    )


#: Turns a submitted sync button into a disabled running state to block double clicks.
_SYNC_ONSUBMIT = (
    "const b=this.querySelector('button[type=submit]');"
    "if(b){b.textContent='同步中';b.disabled=true;}"
)


def _sync_running_button(name: str, aria_label: str) -> Any:
    """Render the disabled ``同步中`` button shown while a sync owns its slot."""
    return fh.Button(
        "同步中",
        type="button",
        disabled=True,
        cls="q-btn q-btn--sm q-btn--ghost opacity-60 cursor-not-allowed",
        data_status="running",
        aria_label=aria_label,
    )


def _sync_button(job_id: str, name: str) -> Any:
    lock = _JOB_LOCKS.get(job_id)
    if lock is not None and lock.locked():
        return _sync_running_button(name, f"同步中：{name}")
    return fh.Form(
        fh.Button(
            "立即同步",
            type="submit",
            cls="q-btn q-btn--sm q-btn--ghost",
            aria_label=f"立即同步：{name}",
        ),
        method="post",
        action=f"/system/jobs/run/{job_id}",
        onsubmit=_SYNC_ONSUBMIT,
        cls="inline-flex m-0",
    )


def _name_cell(name: str, tooltip: str | None) -> Any:
    """Render a job name whose hover text explains the task in plain language."""
    if tooltip:
        return Td(
            Span(name, title=tooltip, cls="cursor-help"),
            cls="px-4 py-3 text-sm font-medium text-gray-900",
        )
    return Td(name, cls="px-4 py-3 text-sm font-medium text-gray-900")


def _minute30_done_label(finished_at: datetime.datetime | None) -> Any:
    text = f"已完成（{finished_at.strftime('%Y-%m-%d %H:%M')}）" if finished_at else "已完成"
    return Span(text, cls="text-sm text-emerald-700", data_status="done")


def _minute_row(completion: tuple[bool, datetime.datetime | None] | None = None) -> Any:
    """Render the all-market 30-minute row: running, completed or clickable sync."""
    from quantide.web.pages import wizard_state

    if wizard_state._sync_status.get("minute30_running"):
        action: Any = _sync_running_button("沪深 30 分钟线", "同步中：沪深 30 分钟线")
    else:
        done, finished_at = _minute30_completion() if completion is None else completion
        action = (
            _minute30_done_label(finished_at)
            if done
            else _sync_button("minute30", "沪深 30 分钟线")
        )
    return Tr(
        Td(
            Span("沪深 30 分钟线", title=MINUTE30_TOOLTIP, cls="cursor-help"),
            cls="px-4 py-3 text-sm font-medium",
        ),
        Td(
            "初始化完成后自动在后台补齐全部沪深股票最近一年的数据；如中途中断可在此继续。",
            colspan=4,
            cls="px-4 py-3 text-sm text-gray-500",
        ),
        Td(
            action,
            A(
                "详情",
                href="/system/jobs/detail/minute30",
                cls="q-btn q-btn--sm q-btn--ghost ml-2",
            ),
            cls="px-4 py-3",
        ),
        id="minute30-sync",
        data_job_id="minute30",
    )


def _build_jobs_table(jobs_status: list[dict[str, Any]]) -> Table:
    """构建任务列表表格"""
    rows = []
    for job in jobs_status:
        if job["id"] in HIDDEN_JOB_IDS:
            continue
        toggle_url = f"/system/jobs/toggle/{job['id']}"
        detail_url = f"/system/jobs/detail/{job['id']}"
        tooltip = job.get("tooltip") or PREDEFINED_JOBS.get(job["id"], {}).get("tooltip")

        rows.append(
            Tr(
                _name_cell(job["name"], tooltip),
                Td(_format_cron(job["cron"]), cls="px-4 py-3 text-sm text-gray-500"),
                Td(
                    _build_job_status_badge(job["enabled"], running=bool(job.get("running"))),
                    cls="px-4 py-3 text-sm",
                ),
                Td(
                    job["last_run"].executed_at.strftime("%Y-%m-%d %H:%M")
                    if job["last_run"]
                    else "--",
                    cls="px-4 py-3 text-sm text-gray-500",
                ),
                Td(
                    A(
                        "禁用" if job["enabled"] else "启用",
                        href=toggle_url,
                        cls="text-sm text-[#e41815] hover:text-[#c91412] mr-2",
                    ),
                    A(
                        "详情",
                        href=detail_url,
                        cls="text-sm text-gray-600 hover:text-gray-800",
                    ),
                    cls="px-4 py-3 text-sm",
                ),
                Td(_sync_button(job["id"], job["name"]), cls="px-4 py-3"),
                cls="hover:bg-gray-50 job-row",
                data_job_id=job["id"],
            )
        )

    return Table(
        Thead(
            Tr(
                Th(
                    "任务名称",
                    cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th(
                    "调度时间",
                    cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th(
                    "运行状态",
                    cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th(
                    "上次执行",
                    cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th("操作", cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase"),
                Th("手动同步", cls="px-4 py-3 text-left text-xs font-medium text-gray-500"),
            )
        ),
        Tbody(*rows, _minute_row()),
        cls="min-w-full divide-y divide-gray-200",
    )


def _build_detail_panel(job_id: str) -> Div:
    """构建任务详情面板"""
    job = _get_job_status(job_id)
    history = _get_job_history(job_id, limit=5)

    return Div(
        Div(
            H3(job["name"], cls="text-lg font-semibold text-gray-900"),
            Button(
                "关闭",
                cls="text-gray-400 hover:text-gray-600 float-right",
                onclick="this.closest('.job-detail').remove()",
            ),
            cls="border-b pb-3 mb-3",
        ),
        Div(
            P(f"调度时间: {_format_cron(job['cron'])}", cls="text-sm text-gray-600 mb-1"),
            P(f"描述: {job['description']}", cls="text-sm text-gray-600 mb-1"),
            P(
                "运行状态：",
                _build_job_status_badge(job["enabled"], running=bool(job.get("running"))),
                cls="text-sm mb-3",
            ),
            cls="mb-4",
        ),
        Div(
            H4("最近执行记录", cls="text-sm font-medium text-gray-700 mb-2"),
            _build_history_table(history),
            cls="mb-4",
        ),
        Div(
            _sync_button(job_id, job["name"]),
            cls="text-center",
        ),
        cls="bg-white rounded-lg shadow-lg p-6 mb-4 job-detail",
    )


# ========== 路由 ==========


def _build_flash(message: str, tone: str) -> Div:
    color_map = {
        "success": ("bg-green-50", "border-green-200", "text-green-700"),
        "error": ("bg-red-50", "border-red-200", "text-red-700"),
    }
    bg, border, text = color_map.get(tone, color_map["success"])
    return Div(message, cls=f"mb-4 rounded-lg border px-4 py-3 text-sm {bg} {border} {text}")


def _build_sync_all_form() -> Any:
    """Build the single entry point for a full manual data sync."""
    return Form(
        Button(
            "手动同步全部数据",
            type="submit",
            cls="q-btn q-btn--primary whitespace-nowrap",
        ),
        action="/system/jobs/sync-all",
        method="post",
        cls="inline-block",
    )


@rt("/")
async def index(req: Request) -> Any:
    """任务列表页面（只读，不触发任务调度副作用）"""
    _init_job_history_table()
    _job_enabled_state.update(_load_persisted_job_enabled_state())

    jobs_status = [
        _get_job_status(job_id) for job_id in PREDEFINED_JOBS if job_id not in HIDDEN_JOB_IDS
    ]
    query = getattr(req, "query_params", {}) or {}
    message = str(query.get("message") or "")
    tone = str(query.get("tone") or "success")

    layout = MainLayout(title="数据同步")
    layout.set_sidebar_active("/system/jobs")

    page_content = Div(
        Div(
            Div(
                UkIcon("clock", size=32, cls="mr-3", style=f"color: {PRIMARY_COLOR};"),
                H2("数据同步", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            _build_sync_all_form(),
            cls="mb-6 flex flex-wrap items-center justify-between gap-4",
        ),
        _build_flash(message, tone) if message else None,
        Div(
            P(
                "点击「立即同步」只执行该行任务一次，不改变定时设置。自动同步范围请在",
                A("数据源", href="/system/datasource/", cls="underline"),
                "中设置。",
                cls="text-sm text-gray-500 mb-4",
            ),
        ),
        Div(
            _build_jobs_table(jobs_status),
            id="jobs-table",
            cls="card overflow-x-auto",
        ),
        minute30_background_notice(notice_id="jobs-minute30-notice"),
        cls="p-4 md:p-8",
    )

    layout.set_main_block(page_content)
    return layout.render(req)


@rt("/sync-all", methods=["POST"])
async def sync_all(req: Request) -> Any:
    """Run the full data maintenance job and report its result on the job page."""
    return await run_job(req, "daily_bars_sync")


@rt("/retry-data-gap", methods=["POST"])
async def retry_data_gap(req: Request) -> Any:
    """Retry unresolved daily data gaps from the risk event center."""
    denied = require_admin(req)
    if denied is not None:
        return denied
    try:
        from quantide.service.data_gaps import DataGapStore

        DataGapStore().release_cooldown()
        message = await asyncio.to_thread(_run_job_now, "daily_bars_sync")
        return RedirectResponse(
            f"/system/risk-events/?message={quote(str(message))}", status_code=303
        )
    except Exception as exc:
        logger.error("Data gap retry failed: {}", exc)
        return RedirectResponse(
            f"/system/risk-events/?message={quote(f'同步失败：{exc}')}&tone=error",
            status_code=303,
        )


@rt("/toggle/{job_id}")
async def toggle_job(req: Request, job_id: str) -> Any:
    """启用/禁用任务"""
    denied = require_admin(req)
    if denied is not None:
        return denied
    job_def = PREDEFINED_JOBS.get(job_id)
    if not job_def or job_id in HIDDEN_JOB_IDS:
        return RedirectResponse("/system/jobs/", status_code=303)

    if job_id in _job_enabled_state:
        current_enabled = _job_enabled_state[job_id]
    else:
        persisted = _load_persisted_job_enabled_state()
        current_enabled = persisted.get(job_id, job_def["enabled"])
    new_enabled = not current_enabled
    _toggle_job(job_id, new_enabled)

    return RedirectResponse("/system/jobs/", status_code=303)


def _start_minute_sync() -> str:
    from quantide.web.pages.wizard_sync import start_minute30_background_sync

    if start_minute30_background_sync(mode="all_shsz", origin=MINUTE30_ORIGIN):
        return "已启动沪深 30 分钟线后台同步。"
    return "30 分钟线正在后台同步，请勿重复提交。"


@rt("/run/{job_id}", methods=["POST"])
async def run_job(req: Request, job_id: str) -> Any:
    """Run only the requested job. Minute backfills own a separate async slot."""
    denied = require_admin(req)
    if denied is not None:
        return denied
    if job_id != "minute30" and (job_id not in PREDEFINED_JOBS or job_id in HIDDEN_JOB_IDS):
        return RedirectResponse("/system/jobs/", status_code=303)
    try:
        if job_id == "minute30":
            message = _start_minute_sync()
        else:
            message = await asyncio.to_thread(_run_job_now, job_id)
    except Exception as exc:
        logger.error("Manual job {} failed: {}", job_id, exc)
        return RedirectResponse(
            f"/system/jobs/?message={quote(f'同步失败：{exc}')}&tone=error", status_code=303
        )
    return RedirectResponse(f"/system/jobs/?message={quote(str(message))}", status_code=303)


@rt("/detail/{job_id}")
async def job_detail(job_id: str) -> Any:
    """任务详情（HTMX 局部更新）"""
    job_def = PREDEFINED_JOBS.get(job_id)
    if job_id != "minute30" and (not job_def or job_id in HIDDEN_JOB_IDS):
        return Div("任务不存在", cls="text-red-500 p-4")

    return _build_detail_panel(job_id)


@rt("/progress/{job_id}")
async def job_progress(job_id: str) -> Any:
    """Return the live minute task progress fragment used by the detail panel."""
    if job_id != "minute30":
        return Span()
    return _job_progress_detail(job_id)
