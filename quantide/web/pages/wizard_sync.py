"""Initialization UI backed by the shared durable data pipeline."""

import asyncio
import datetime
from typing import TYPE_CHECKING, cast

from loguru import logger

from quantide.data.models.calendar import calendar
from quantide.data.models.sync_task import DataSyncTask
from quantide.service.background import run_blocking
from quantide.service.data_sync import SyncParams, data_sync_service
from quantide.service.init_wizard import init_wizard
from quantide.service.maintenance import MAJOR_INDICES
from quantide.service.sync_jobs import wait_for_sync
from quantide.web.pages import wizard_state

if TYPE_CHECKING:
    from quantide.service.minute30_plan import Minute30Request
from quantide.web.pages.wizard_state import _set_download_error, _update_sync_status

_background_tasks: set[asyncio.Task[None]] = set()
#: The optional minute download must never hold the wizard open indefinitely.
MINUTE30_SYNC_TIMEOUT_SECONDS = 120.0


def start_wizard_sync(start_date: datetime.date | None) -> None:
    """Retain ownership of downloads until completion or ASGI shutdown."""
    task = asyncio.create_task(_run_data_sync(start_date))
    if task is not None:
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def stop_wizard_sync() -> None:
    """Cancel downloads and wait for their worker before closing storage."""
    tasks = tuple(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _show_failure(error: object) -> None:
    text = str(error)
    _set_download_error(f"下载失败：{text}")
    _update_sync_status(
        cast(int, wizard_state._sync_status["progress"]),
        "同步失败",
        f"同步失败: {text}",
        error=text,
    )


def _apply_task_progress(task: DataSyncTask | None) -> None:
    """Display persisted progress without treating a stage event as completion."""
    if task is None:
        return
    if task.error:
        _show_failure(task.error)
        return
    _update_sync_status(min(99, task.progress), "正在同步数据", task.message or "正在同步数据")


async def _wait_for_pipeline(task_id: str) -> None:
    await wait_for_sync(task_id, _apply_task_progress, data_sync_service)


def _minute30_request(state: object) -> "Minute30Request":
    """Resolve the wizard's 30-minute choice into a download request."""
    from quantide.service.minute30_plan import minute30_request

    mode = str(getattr(state, "minute30_mode", "example_pool") or "example_pool")
    return minute30_request(mode)


def _minute30_progress(task: DataSyncTask | None) -> None:
    """Record minute-download progress separately from the core status."""
    if task is None:
        return
    wizard_state._sync_status["minute30_progress"] = int(task.progress)
    if task.error:
        wizard_state._sync_status["minute30_error"] = task.error


def _run_post_minute30_consistency() -> None:
    """Run local D-42 consistency check after 30m download finishes."""
    from quantide.data.datasets.consistency import run_and_persist_local_consistency

    report = run_and_persist_local_consistency(source="wizard")
    if report is not None:
        wizard_state._sync_status["consistency_report"] = report.as_dict()


async def _run_minute30_sync(state: object, start: datetime.date, end: datetime.date) -> None:
    """Download the optional 30-minute window *after* core initialization.

    30-minute data is an optional dataset: a failure here must not undo a
    completed core initialization, and it must not delay it either.  The
    backfill resumes from existing coverage, so re-running is cheap.
    """
    from quantide.service.minute30_plan import minute30_request

    request = _minute30_request(state)
    if not request.downloads:
        return
    try:
        mode = getattr(request, "mode", None)
        scoped = (
            minute30_request(str(mode), end=end)
            if mode in {"example_pool", "all_shsz"}
            else request
        )
        minute_start = max(start, scoped.start) if scoped.start is not None else start
        minute_end = scoped.end if scoped.end is not None else end
        params = SyncParams(
            minute_start,
            minute_end,
            include_minute=True,
            minute_assets=list(request.assets),
        )
        task = data_sync_service.create_task(params)
        # A quiet progress callback: the optional job must not overwrite the
        # "initialization complete" status the core pipeline just published.
        await asyncio.wait_for(
            wait_for_sync(task.task_id, _minute30_progress, data_sync_service),
            timeout=MINUTE30_SYNC_TIMEOUT_SECONDS,
        )
        _run_post_minute30_consistency()
    except asyncio.CancelledError:
        raise
    except Exception:
        # Optional dataset: log it and keep the completed core initialization.
        logger.exception("30 分钟线下载未完成；核心初始化不受影响")
        wizard_state._sync_status["minute30_error"] = "30 分钟线未下载完成，可在数据任务中重试"


async def _run_data_sync(start_date: datetime.date | None = None) -> None:
    """Use the same stages, failures and checkpoints as daily maintenance."""
    wizard_state._sync_status.update(is_running=True, completed=False, error=None)
    _set_download_error(None)
    try:
        from quantide.data import init_data

        state = init_wizard.get_state(force_refresh=True)
        init_data(state.app_home, init_db=True)
        # Refresh before selecting the endpoint; the pipeline also owns calendar
        # validation for ordinary data-page and scheduled runs.
        await run_blocking(calendar.update)
        end = calendar.last_trade_date()
        start = min(start_date or state.history_start_date or state.epoch, end)
        params = SyncParams(
            start,
            end,
            index_codes=list(MAJOR_INDICES),
            include_minute=False,
        )
        task = data_sync_service.create_task(params)
        wizard_state._sync_status["current_task"] = task.task_id
        await _wait_for_pipeline(task.task_id)
        init_wizard.complete_initialization()
        _set_download_error(None)
        _update_sync_status(100, "初始化数据下载完成", "初始化数据下载完成", completed=True)
        await _run_minute30_sync(state, start, end)
    except asyncio.CancelledError:
        _show_failure("服务停止，初始化被中断；可从数据任务继续")
        raise
    except Exception as exc:
        logger.exception("初始化数据同步失败")
        _show_failure(exc)
    finally:
        wizard_state._sync_status["is_running"] = False
