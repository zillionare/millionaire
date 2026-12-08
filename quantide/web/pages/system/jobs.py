"""系统设置 - 定时任务模块

提供定时任务的可视化管理，包括查看任务列表、启用/禁用任务、
手动触发执行、查看最近执行结果。
"""

from __future__ import annotations

import asyncio
import datetime
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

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
from quantide.core.scheduler import scheduler
from quantide.data.models.calendar import calendar as trade_calendar
from quantide.data.models.stocks import stock_list
from quantide.data.sqlite import db
from quantide.service import maintenance
from quantide.web.application import fast_app
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.system._auth import require_admin
from quantide.web.theme import PRIMARY_COLOR, AppTheme

# 定义子路由应用
system_jobs_app, rt = fast_app(hdrs=AppTheme.headers())


# ========== 预置任务定义 ==========

PREDEFINED_JOBS: dict[str, dict[str, Any]] = {
    "daily_bars_sync": {
        "name": "每日数据维护",
        "cron": "35 17,18 * * 1-5",  # 收盘后 17:35/18:35，周一到周五
        "description": "统一补齐日线、30 分钟、市值、指数与成分（17:35 主跑，18:35 重试）",
        "enabled": True,
    },
    "stock_list_sync": {
        "name": "股票列表同步",
        "cron": "0 16 * * *",  # 每天 16:00
        "description": "更新证券列表（上市/退市）",
        "enabled": True,
    },
    "calendar_sync": {
        "name": "交易日历同步",
        "cron": "0 9 * * 1",  # 每周一 09:00
        "description": "更新节假日和调休数据",
        "enabled": True,
    },
    "daily_snapshot": {
        "name": "日终快照",
        "cron": "5 15 * * 1-5",  # 每天 15:05，周一到周五
        "description": "记录当天收盘持仓快照",
        "enabled": True,
    },
    "market_snapshot": {
        "name": "行情快照",
        "cron": "*/5 9-15 * * 1-5",  # 每5分钟，9点到15点，周一到周五
        "description": "记录最新行情数据",
        "enabled": True,
    },
}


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
    status: str = "success"  # success, error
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
    """获取任务最近执行记录"""
    _init_job_history_table()
    records = list(
        db["job_history"].rows_where(
            "job_id = ?",
            [job_id],
            order_by="executed_at desc",
            limit=limit,
        )
    )
    return [JobHistoryRecord.from_dict(dict(r)) for r in records]


def _get_all_job_history(limit: int = 20) -> list[JobHistoryRecord]:
    """获取所有任务最近执行记录"""
    _init_job_history_table()
    records = list(
        db["job_history"].rows_where(
            order_by="executed_at desc",
            limit=limit,
        )
    )
    return [JobHistoryRecord.from_dict(dict(r)) for r in records]


# ========== 任务执行函数 ==========


def _run_daily_bars_sync() -> None:
    """日线数据同步任务"""
    try:
        message = maintenance.maintain_data()
        _save_job_history("daily_bars_sync", "每日数据维护", "success", message)
    except Exception as exc:
        logger.exception("每日数据维护失败")
        _save_job_history("daily_bars_sync", "每日数据维护", "error", str(exc))


def _run_stock_list_sync() -> None:
    """股票列表同步任务"""
    logger.info("Running stock list sync job")
    try:
        stock_list.update()
        _save_job_history("stock_list_sync", "股票列表同步", "success", "更新完成")
    except Exception as e:
        logger.error(f"Stock list sync failed: {e}")
        _save_job_history("stock_list_sync", "股票列表同步", "error", str(e))


def _run_calendar_sync() -> None:
    """交易日历同步任务"""
    logger.info("Running calendar sync job")
    try:
        trade_calendar.update()
        _save_job_history("calendar_sync", "交易日历同步", "success", "更新完成")
    except Exception as e:
        logger.error(f"Calendar sync failed: {e}")
        _save_job_history("calendar_sync", "交易日历同步", "error", str(e))


def _run_snapshot(job_id: str, label: str, operation: Callable[[], str]) -> None:
    try:
        message = operation()
        _save_job_history(job_id, label, "success", message)
    except Exception as exc:
        _save_job_history(job_id, label, "error", str(exc))


def _run_daily_snapshot() -> None:
    """日终快照任务。"""
    from quantide.service.maintenance import snapshot_accounts

    _run_snapshot("daily_snapshot", "日终快照", snapshot_accounts)


def _run_market_snapshot() -> None:
    """行情快照任务。"""
    from quantide.service.maintenance import snapshot_market

    _run_snapshot("market_snapshot", "行情快照", snapshot_market)


JOB_FUNCTIONS = {
    "daily_bars_sync": _run_daily_bars_sync,
    "stock_list_sync": _run_stock_list_sync,
    "calendar_sync": _run_calendar_sync,
    "daily_snapshot": _run_daily_snapshot,
    "market_snapshot": _run_market_snapshot,
}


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
    func = JOB_FUNCTIONS.get(job_id)
    if not job_def or func is None:
        return
    # ``CronTrigger`` defaults to the *host* timezone. Without the explicit
    # market timezone a UTC host fires every crontab field hours late even
    # though the scheduler object itself is configured for Shanghai.
    trigger = CronTrigger.from_crontab(job_def["cron"], timezone=_scheduler_timezone())
    scheduler.add_job(
        func,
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
            _run_daily_bars_sync,
            "date",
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


def _run_job_now(job_id: str) -> None:
    """立即执行任务"""
    func = JOB_FUNCTIONS.get(job_id)
    if func:
        import asyncio
        import time

        start = time.time()
        try:
            if asyncio.iscoroutinefunction(func):
                asyncio.run(func())
            else:
                func()
            duration_ms = int((time.time() - start) * 1000)
            _save_job_history(
                job_id,
                PREDEFINED_JOBS[job_id]["name"],
                "success",
                "手动执行成功",
                duration_ms,
            )
        except Exception as e:
            duration_ms = int((time.time() - start) * 1000)
            _save_job_history(
                job_id,
                PREDEFINED_JOBS[job_id]["name"],
                "error",
                str(e),
                duration_ms,
            )
            raise


def _get_job_status(job_id: str) -> dict[str, Any]:
    """获取任务状态"""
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
        "enabled": enabled,
        "has_scheduler_job": job is not None,
        "next_run": job.next_run_time.isoformat() if job and job.next_run_time else None,
        "last_run": last_run,
    }


def _format_cron(cron: str) -> str:
    """将 cron 表达式格式化为可读文本"""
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


def _build_job_status_badge(enabled: bool) -> Span:
    """构建状态徽章"""
    if enabled:
        return Span("运行中", cls="text-green-600 font-medium")
    return Span("已停止", cls="text-red-600 font-medium")


def _build_status_dot(enabled: bool) -> str:
    """构建状态圆点"""
    if enabled:
        return "🟢"
    return "🔴"


def _build_history_table(history: list[JobHistoryRecord]) -> Table:
    """构建历史记录表格"""
    rows = []
    for record in history:
        status_icon = "✅" if record.status == "success" else "❌"
        status_cls = "text-green-600" if record.status == "success" else "text-red-600"
        rows.append(
            Tr(
                Td(record.executed_at.strftime("%Y-%m-%d %H:%M:%S"), cls="px-4 py-2 text-sm"),
                Td(
                    Span(
                        f"{status_icon} {'成功' if record.status == 'success' else '失败'}",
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
                Th("状态", cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase"),
                Th("说明", cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase"),
            )
        ),
        Tbody(*rows),
        cls="min-w-full divide-y divide-gray-200",
    )


def _build_jobs_table(jobs_status: list[dict[str, Any]]) -> Table:
    """构建任务列表表格"""
    rows = []
    for job in jobs_status:
        _build_status_dot(job["enabled"])
        toggle_url = f"/system/jobs/toggle/{job['id']}"
        detail_url = f"/system/jobs/detail/{job['id']}"

        rows.append(
            Tr(
                Td(job["name"], cls="px-4 py-3 text-sm font-medium text-gray-900"),
                Td(_format_cron(job["cron"]), cls="px-4 py-3 text-sm text-gray-500"),
                Td(_build_job_status_badge(job["enabled"]), cls="px-4 py-3 text-sm"),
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
                cls="hover:bg-gray-50 cursor-pointer job-row",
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
                Th("状态", cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase"),
                Th(
                    "上次执行",
                    cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase",
                ),
                Th("操作", cls="px-4 py-3 text-left text-xs font-medium text-gray-500 uppercase"),
            )
        ),
        Tbody(*rows),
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
            P("状态: ", cls="text-sm text-gray-600 mb-3"),
            cls="mb-4",
        ),
        Div(
            H4("最近执行记录", cls="text-sm font-medium text-gray-700 mb-2"),
            _build_history_table(history),
            cls="mb-4",
        ),
        Div(
            A(
                "立即执行",
                href=f"/system/jobs/run/{job_id}",
                cls="btn btn-primary",
            ),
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

    jobs_status = [_get_job_status(job_id) for job_id in PREDEFINED_JOBS]
    query = getattr(req, "query_params", {}) or {}
    message = str(query.get("message") or "")
    tone = str(query.get("tone") or "success")

    layout = MainLayout(title="定时任务")
    layout.set_sidebar_active("/system/jobs")

    page_content = Div(
        Div(
            Div(
                UkIcon("clock", size=32, cls="mr-3", style=f"color: {PRIMARY_COLOR};"),
                H2("定时任务", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            _build_sync_all_form(),
            cls="mb-6 flex items-start justify-between gap-4",
        ),
        _build_flash(message, tone) if message else None,
        Div(
            P(
                "系统预置定时任务，用于自动同步行情数据和执行日终处理；"
                "同步操作与执行记录统一在本页查看。",
                cls="text-sm text-gray-500 mb-4",
            ),
        ),
        Div(
            _build_jobs_table(jobs_status),
            id="jobs-table",
            cls="bg-white rounded-lg shadow overflow-hidden",
        ),
        cls="p-8",
    )

    layout.set_main_block(page_content)
    return layout.render(req)


@rt("/sync-all", methods=["POST"])
async def sync_all(req: Request) -> Any:
    """Run the full data maintenance job and report its result on the job page."""
    import time
    from urllib.parse import quote

    denied = require_admin(req)
    if denied is not None:
        return denied
    start = time.time()
    try:
        message = await asyncio.to_thread(maintenance.maintain_data)
    except Exception as exc:
        duration_ms = int((time.time() - start) * 1000)
        _save_job_history("daily_bars_sync", "每日数据维护", "error", str(exc), duration_ms)
        logger.error(f"Manual full sync failed: {exc}")
        return RedirectResponse(
            f"/system/jobs/?message={quote(f'同步失败：{exc}')}&tone=error",
            status_code=303,
        )
    duration_ms = int((time.time() - start) * 1000)
    _save_job_history("daily_bars_sync", "每日数据维护", "success", message, duration_ms)
    return RedirectResponse(
        f"/system/jobs/?message={quote('已执行全部数据同步，结果见下方执行记录')}",
        status_code=303,
    )


@rt("/toggle/{job_id}")
async def toggle_job(req: Request, job_id: str) -> Any:
    """启用/禁用任务"""
    denied = require_admin(req)
    if denied is not None:
        return denied
    job_def = PREDEFINED_JOBS.get(job_id)
    if not job_def:
        return RedirectResponse("/system/jobs/", status_code=303)

    if job_id in _job_enabled_state:
        current_enabled = _job_enabled_state[job_id]
    else:
        persisted = _load_persisted_job_enabled_state()
        current_enabled = persisted.get(job_id, job_def["enabled"])
    new_enabled = not current_enabled
    _toggle_job(job_id, new_enabled)

    return RedirectResponse("/system/jobs/", status_code=303)


@rt("/run/{job_id}")
async def run_job(req: Request, job_id: str) -> Any:
    """手动执行任务"""
    denied = require_admin(req)
    if denied is not None:
        return denied
    job_def = PREDEFINED_JOBS.get(job_id)
    if not job_def:
        return RedirectResponse("/system/jobs/", status_code=303)

    try:
        _run_job_now(job_id)
        logger.info(f"Job {job_id} executed manually")
    except Exception as e:
        logger.error(f"Job {job_id} execution failed: {e}")

    return RedirectResponse("/system/jobs/", status_code=303)


@rt("/detail/{job_id}")
async def job_detail(job_id: str) -> Any:
    """任务详情（HTMX 局部更新）"""
    job_def = PREDEFINED_JOBS.get(job_id)
    if not job_def:
        return Div("任务不存在", cls="text-red-500 p-4")

    return _build_detail_panel(job_id)
