"""Initialization UI backed by the shared durable data pipeline."""

import asyncio
import datetime
import uuid
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from quantide.config.settings import get_settings
from quantide.data.models.calendar import calendar
from quantide.data.models.sync_task import DataSyncTask
from quantide.service.background import run_blocking
from quantide.service.data_sync import SyncParams, data_sync_service
from quantide.service.init_wizard import init_wizard
from quantide.service.maintenance import MAJOR_INDICES, published_history_end
from quantide.service.minute30_plan import clamp_request
from quantide.service.sync_jobs import wait_for_sync
from quantide.web.pages import wizard_state

if TYPE_CHECKING:
    from quantide.service.minute30_plan import Minute30Request
from quantide.web.pages.wizard_state import _set_download_error, _update_sync_status

_background_tasks: set[asyncio.Task[Any]] = set()
#: Active owner token for the single 30-minute background download slot.
_minute30_owner_id: str | None = None
#: Active owner token for the single core initialization pipeline slot.
_core_sync_owner_id: str | None = None
#: The optional minute download must never hold the wizard open indefinitely.
MINUTE30_SYNC_TIMEOUT_SECONDS = 120.0


def _claim_core_sync_owner() -> str | None:
    """Reserve the single core pipeline slot before any coroutine is scheduled.

    The running flag is published here, in the caller's turn, so a second start
    in the same event-loop turn sees the reservation and is refused.  Without
    this, two starts could both observe an idle flag and each spawn a pipeline.
    """
    global _core_sync_owner_id
    if _core_sync_owner_id is not None or wizard_state._sync_status.get("is_running"):
        return None
    owner_id = uuid.uuid4().hex
    _core_sync_owner_id = owner_id
    reset_core_sync_status()
    return owner_id


def _release_core_sync_owner(owner_id: str) -> None:
    """Clear the core slot only for its owning run."""
    global _core_sync_owner_id
    if _core_sync_owner_id == owner_id:
        _core_sync_owner_id = None
        wizard_state._sync_status["is_running"] = False


def _claim_minute30_owner(mode: str) -> str | None:
    """Atomically reserve the 30-minute background slot before scheduling coroutines."""
    global _minute30_owner_id
    if _minute30_owner_id is not None or wizard_state._sync_status.get("minute30_running"):
        return None
    owner_id = uuid.uuid4().hex
    _minute30_owner_id = owner_id
    wizard_state._sync_status.update(
        minute30_mode=mode,
        minute30_running=True,
        minute30_done=False,
        minute30_progress=0,
        minute30_error=None,
    )
    return owner_id


def _release_minute30_owner(owner_id: str) -> None:
    """Release the 30-minute running state only for the job that owns it."""
    global _minute30_owner_id
    if _minute30_owner_id == owner_id:
        _minute30_owner_id = None
        wizard_state._sync_status["minute30_running"] = False


def reset_core_sync_status(*, stage: str = "正在初始化", message: str = "正在初始化...") -> None:
    """Reset core sync progress without wiping an active detached minute30 owner."""
    updates: dict[str, Any] = {
        "is_running": True,
        "current_task": "",
        "progress": 0,
        "stage": stage,
        "message": message,
        "completed": False,
        "error": None,
    }
    if _minute30_owner_id is None:
        updates.update(wizard_state.DEFAULT_MINUTE30_STATUS)
    wizard_state._sync_status.update(updates)


def _schedule_maintenance_catch_up() -> None:
    """Trigger the deferred startup maintenance pass after background minute work."""
    try:
        from quantide.web.pages.system.jobs import _init_scheduler_jobs

        _init_scheduler_jobs(catch_up=True)
    except Exception:
        logger.exception("启动后台历史数据补齐失败")


async def _run_minute30_background_job(
    mode: str,
    origin: str,
    start: datetime.date | None,
    end: datetime.date | None,
    owner_id: str,
    catch_up_after: bool,
) -> None:
    """Resolve one background window and run it while holding ``owner_id``."""
    from quantide.data import init_data
    from quantide.service.minute30_plan import minute30_request

    cancelled = False
    try:
        state = init_wizard.get_state(force_refresh=True)
        init_data(state.app_home, init_db=True)
        window_end = end or calendar.last_trade_date() or datetime.date.today()
        epoch = getattr(state, "epoch", None) or get_settings().epoch
        req = minute30_request(
            mode,
            end=window_end,
            epoch=epoch,
            history_start=getattr(state, "history_start_date", None),
        )
        window_start = start or req.start or (window_end - datetime.timedelta(days=365))
        await _run_minute30_sync(
            state,
            window_start,
            window_end,
            req,
            observe_timeout=None,
            owner_id=owner_id,
            origin=origin,
        )
    except asyncio.CancelledError:
        cancelled = True
        _release_minute30_owner(owner_id)
        raise
    except Exception:
        logger.exception("启动 30 分钟线后台补齐失败")
        if _minute30_owner_id == owner_id:
            wizard_state._sync_status["minute30_error"] = "30 分钟线未下载完成，可在数据任务中重试"
        _release_minute30_owner(owner_id)
    finally:
        if catch_up_after and not cancelled:
            _schedule_maintenance_catch_up()


def start_minute30_background_sync(
    mode: str = "all_shsz",
    origin: str = "",
    *,
    start: datetime.date | None = None,
    end: datetime.date | None = None,
    catch_up_after: bool = False,
) -> bool:
    """Trigger an asynchronous 30-minute backfill job from System Settings/wizard.

    Returns ``False`` when a 30-minute background download is already active.
    ``origin`` is stored on the persisted task so the jobs page can recognise
    its own completed one-off run after a restart.  Optional ``start``/``end``
    preserve the wizard's resolved window; ``catch_up_after`` defers the
    maintenance catch-up pass until this background job releases the shared
    sync slot, so both never race for it.
    """
    owner_id = _claim_minute30_owner(mode)
    if owner_id is None:
        return False

    def _on_done(done_task: asyncio.Task[None]) -> None:
        _background_tasks.discard(done_task)
        _release_minute30_owner(owner_id)

    task = asyncio.create_task(
        _run_minute30_background_job(mode, origin, start, end, owner_id, catch_up_after)
    )
    if task is not None:
        _background_tasks.add(task)
        task.add_done_callback(_on_done)
    else:
        _release_minute30_owner(owner_id)
    return True


def start_wizard_sync(start_date: datetime.date | None, app: object | None = None) -> bool:
    """Retain ownership of downloads until completion or ASGI shutdown.

    Returns ``False`` when a core initialization pipeline is already running; the
    reservation is taken in this turn so two starts cannot both succeed.
    """
    owner_id = _claim_core_sync_owner()
    if owner_id is None:
        return False
    try:
        task = asyncio.create_task(_run_data_sync(start_date, app, owner_id=owner_id))
    except BaseException:
        _release_core_sync_owner(owner_id)
        raise
    if task is not None:
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    return True


async def stop_wizard_sync() -> None:
    """Cancel downloads and wait for their worker before closing storage."""
    global _core_sync_owner_id, _minute30_owner_id
    tasks = tuple(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if not _background_tasks:
        _core_sync_owner_id = None
        wizard_state._sync_status["is_running"] = False
    if not _background_tasks and _minute30_owner_id is not None:
        _minute30_owner_id = None
        wizard_state._sync_status["minute30_running"] = False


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

    mode = str(getattr(state, "minute30_mode", "all_shsz") or "all_shsz")
    return minute30_request(mode)


def _minute30_progress(task: DataSyncTask | None) -> None:
    """Record minute-download progress separately from the core status."""
    if task is None:
        return
    wizard_state._sync_status["minute30_progress"] = int(task.progress)
    if task.message:
        wizard_state._sync_status["minute30_message"] = task.message
    if task.error:
        wizard_state._sync_status["minute30_error"] = task.error


def _run_post_minute30_consistency() -> None:
    """Run local D-42 consistency check after 30m download finishes."""
    from quantide.data.datasets.consistency import run_and_persist_local_consistency

    report = run_and_persist_local_consistency(source="wizard")
    if report is not None:
        wizard_state._sync_status["consistency_report"] = report.as_dict()


def _claim_minute30_for_request(request: object) -> str | None:
    """Claim minute30 ownership and announce status only if ownership succeeded."""
    if not getattr(request, "downloads", False):
        return None
    mode = str(getattr(request, "mode", "") or "none")
    owner_id = _claim_minute30_owner(mode)
    if owner_id is None:
        return None
    _announce_minute30(request)
    return owner_id


def _announce_minute30(request: object) -> None:
    """Publish the optional job state *before* the core run reports completion.

    Ordering matters: the SSE consumer may react to ``completed`` immediately,
    so the 30-minute status must already say "running" or the browser could
    close the stream and claim the optional download finished.
    """
    if not getattr(request, "downloads", False):
        return
    mode = str(getattr(request, "mode", "") or "none")
    status = wizard_state._sync_status
    status["minute30_mode"] = mode
    status["minute30_running"] = True
    status["minute30_done"] = False
    status["minute30_progress"] = 0
    status["minute30_error"] = None
    status["minute30_message"] = (
        "全部沪深标的 30 分钟线正在后台下载，可继续使用系统；北交所分钟线不在覆盖内"
        if mode == "all_shsz"
        else "示例标的 30 分钟线正在后台下载"
    )


def _start_all_shsz_follow_up(
    start: datetime.date,
    end: datetime.date,
    *,
    catch_up_after: bool = False,
) -> bool:
    """Start the wizard's full all-market backfill detached after init completes."""
    from quantide.web.pages.system.jobs import MINUTE30_ORIGIN

    return start_minute30_background_sync(
        mode="all_shsz",
        origin=MINUTE30_ORIGIN,
        start=start,
        end=end,
        catch_up_after=catch_up_after,
    )


async def _drive_minute30_job(task_id: str, owner_id: str) -> bool:
    """Run one detached 30-minute backfill job to completion.

    Returns ``True`` only when the underlying persisted task finished as
    ``done``.  Any follow-up background job is scheduled by the caller after
    the wizard has completed, never awaited from this observer.
    """
    status = wizard_state._sync_status
    succeeded = False

    def _owned_progress(task: DataSyncTask | None) -> None:
        if _minute30_owner_id == owner_id:
            _minute30_progress(task)

    try:
        await wait_for_sync(task_id, _owned_progress, data_sync_service)
        succeeded = True
        if _minute30_owner_id == owner_id:
            status["minute30_done"] = True
            status["minute30_message"] = "30 分钟线后台下载已完成"
        _run_post_minute30_consistency()
    except asyncio.CancelledError:
        if _minute30_owner_id == owner_id:
            status["minute30_error"] = "30 分钟线后台下载被中断，可在数据任务中重试"
        raise
    except Exception:
        # Optional dataset: log it and keep the completed core initialization.
        logger.exception("30 分钟线下载未完成；核心初始化不受影响")
        if _minute30_owner_id == owner_id:
            status["minute30_error"] = "30 分钟线未下载完成，可在数据任务中重试"
    finally:
        _release_minute30_owner(owner_id)
    return succeeded


def _build_minute30_params(
    request: "Minute30Request",
    start: datetime.date,
    end: datetime.date,
    *,
    epoch: datetime.date | None = None,
    history_start: datetime.date | None = None,
    origin: str = "",
) -> SyncParams:
    """Build the minute-only task for one request, clamped to the history floor.

    The task runs the minute stage alone: the historical minute download must not
    depend on today's daily/daily_basic publication or permission.
    """
    from quantide.service.minute30_plan import clamp_request, minute30_request

    mode = getattr(request, "mode", None)
    scoped = (
        minute30_request(str(mode), end=end) if mode in {"example_pool", "all_shsz"} else request
    )
    if epoch is not None:
        scoped = clamp_request(scoped, epoch=epoch, history_start=history_start)
    # Both the caller's start and the request window are clipped to the floor,
    # so the minute task can never start before epoch.
    floor = max(epoch, history_start) if epoch and history_start else epoch
    minute_start = max(start, scoped.start) if scoped.start is not None else start
    if floor is not None:
        minute_start = max(minute_start, floor)
    minute_end = scoped.end if scoped.end is not None else end
    exchanges = list(getattr(scoped, "exchanges", ()) or getattr(request, "exchanges", ()))
    return SyncParams(
        minute_start,
        minute_end,
        include_minute=True,
        minute_assets=list(request.assets),
        minute_exchanges=exchanges,
        stages=["minute_bars"],
        origin=origin,
    )


def _create_minute30_task(
    state: object,
    start: datetime.date,
    end: datetime.date,
    request: "Minute30Request",
    origin: str,
    owner_id: str,
) -> Any | None:
    epoch = getattr(state, "epoch", None)
    history_start = getattr(state, "history_start_date", None)
    try:
        params = _build_minute30_params(
            request, start, end, epoch=epoch, history_start=history_start
        )
        if origin:
            params.origin = origin
        return data_sync_service.create_task(params)
    except Exception:
        logger.exception("创建 30 分钟线下载任务失败；核心初始化不受影响")
        if _minute30_owner_id == owner_id:
            wizard_state._sync_status["minute30_error"] = "30 分钟线未下载完成，可在数据任务中重试"
        return None


async def _observe_minute30_job(
    job: asyncio.Task[bool], observe_timeout: float | None
) -> bool | None:
    """Return completion, or None when the page stops observing a live job."""
    if observe_timeout is None:
        return await job
    try:
        return await asyncio.wait_for(asyncio.shield(job), timeout=observe_timeout)
    except TimeoutError:
        logger.info("30 分钟线后台下载仍在继续运行（页面已停止阻塞等待）")
        return None


async def _run_minute30_sync(
    state: object,
    start: datetime.date,
    end: datetime.date,
    request: "Minute30Request | None" = None,
    *,
    observe_timeout: float | None = MINUTE30_SYNC_TIMEOUT_SECONDS,
    owner_id: str | None = None,
    origin: str = "",
) -> bool:
    """Download the optional 30-minute window *after* core initialization.

    The durable background job is decoupled from page observation: hitting
    ``observe_timeout`` stops waiting for the wizard page without cancelling the
    underlying backfill task, so ``all_shsz`` can keep running to completion.
    Returns whether the observed job finished successfully.
    """
    request = request if request is not None else _minute30_request(state)
    if not request.downloads:
        if owner_id is not None:
            _release_minute30_owner(owner_id)
        return False
    if owner_id is None:
        owner_id = _claim_minute30_for_request(request)
        if owner_id is None:
            return False
    elif _minute30_owner_id == owner_id:
        _announce_minute30(request)
    task = _create_minute30_task(state, start, end, request, origin, owner_id)
    if task is None:
        _release_minute30_owner(owner_id)
        return False

    def _on_job_done(done_task: asyncio.Task[bool]) -> None:
        _background_tasks.discard(done_task)
        _release_minute30_owner(owner_id)

    job = asyncio.create_task(_drive_minute30_job(task.task_id, owner_id))
    _background_tasks.add(job)
    job.add_done_callback(_on_job_done)
    completed = await _observe_minute30_job(job, observe_timeout)
    return bool(completed)


def minute30_status_payload() -> dict[str, Any]:
    """Describe the optional 30-minute background job for the visible UI.

    ``done`` is only true once the background download actually finished; while
    it still runs the payload says so explicitly, so a completed core
    initialization is never reported as a completed minute download.
    """
    from quantide.service.baostock_usage import (
        active_minute_uses_baostock,
        throttle_diagnostic_text,
    )

    status = wizard_state._sync_status
    mode = str(status.get("minute30_mode") or "none")
    running = bool(status.get("minute30_running"))
    done = bool(status.get("minute30_done")) and not running
    usage = throttle_diagnostic_text() if mode != "none" and active_minute_uses_baostock() else ""
    return {
        "mode": mode,
        "running": running,
        "done": done,
        "completed": done,
        "progress": int(cast(int, status.get("minute30_progress") or 0)),
        "message": str(status.get("minute30_message") or ""),
        "error": status.get("minute30_error"),
        "usage": usage,
    }


def sync_should_finish() -> bool:
    """Return whether the SSE stream may close.

    A completed core download alone is not the end while the optional 30-minute
    background job is still running: the browser must keep receiving its state.
    """
    status = wizard_state._sync_status
    if status.get("error"):
        return True
    if not status.get("completed"):
        return False
    return not bool(status.get("minute30_running"))


def _wizard_sync_window(
    state: object, start_date: datetime.date | None, end: datetime.date
) -> tuple[datetime.date, datetime.date, bool]:
    epoch = getattr(state, "epoch", None) or get_settings().epoch
    history_start = getattr(state, "history_start_date", None)
    start = min(start_date or history_start or epoch, end)
    effective_start = max(start, epoch)
    return start, effective_start, effective_start > epoch


async def _run_minute30_phase(
    state: object,
    start: datetime.date,
    end: datetime.date,
    minute_request: "Minute30Request",
    minute_owner: str | None,
) -> bool:
    """Await the wizard's selected example-pool minute job; all-market stays background."""
    if minute_owner is None:
        return False
    from quantide.web.pages.system.jobs import MINUTE30_ORIGIN

    mode = str(getattr(minute_request, "mode", "") or "")
    _update_sync_status(
        95,
        "核心数据下载完成",
        "核心数据下载完成，正在补齐 30 分钟线",
    )
    return await _run_minute30_sync(
        state,
        start,
        end,
        minute_request,
        observe_timeout=None,
        owner_id=minute_owner,
        origin=MINUTE30_ORIGIN if mode == "all_shsz" else "",
    )


async def _run_data_sync(
    start_date: datetime.date | None = None,
    app: object | None = None,
    *,
    owner_id: str | None = None,
) -> None:
    """Use the same stages, failures and checkpoints as daily maintenance.

    ``owner_id`` is the reservation taken by :func:`start_wizard_sync`; only that
    owner may clear the running flag, so a completed job cannot erase a newer
    run's state.  Direct callers (tests, embedders) pass no token and keep the
    previous behaviour.
    """
    reset_core_sync_status(stage="", message="")
    _set_download_error(None)
    try:
        from quantide.data import init_data

        state = init_wizard.get_state(force_refresh=True)
        init_data(state.app_home, init_db=True)
        # Refresh before selecting the endpoint; the pipeline also owns calendar
        # validation for ordinary data-page and scheduled runs.
        await run_blocking(calendar.update)
        raw_end = calendar.last_trade_date()
        end = published_history_end(raw_end) or raw_end
        # The window is clipped to the shared history floor (epoch when the saved
        # history start precedes it) so wizard, settings and scheduled jobs agree.
        start, effective_start, catch_up = _wizard_sync_window(state, start_date, end)
        params = SyncParams(
            effective_start,
            end,
            index_codes=list(MAJOR_INDICES),
            include_minute=False,
        )
        task = data_sync_service.create_task(params)
        wizard_state._sync_status["current_task"] = task.task_id
        await _wait_for_pipeline(task.task_id)
        init_wizard.complete_initialization()
        _set_download_error(None)
        await _finish_sync_and_follow_up(state, app, start, end, catch_up)
    except asyncio.CancelledError:
        _show_failure("服务停止，初始化被中断；可从数据任务继续")
        raise
    except Exception as exc:
        logger.exception("初始化数据同步失败")
        _show_failure(exc)
    finally:
        if owner_id is not None:
            _release_core_sync_owner(owner_id)
        else:
            wizard_state._sync_status["is_running"] = False


async def _finish_sync_and_follow_up(
    state: object,
    app: object | None,
    start: datetime.date,
    end: datetime.date,
    catch_up: bool,
) -> None:
    """Complete the wizard and detach any all-market backfill after init."""
    # Claim the minute30 owner before announcing completion so an active
    # external owner (e.g. System Settings) keeps its status untouched.
    minute_request = clamp_request(
        _minute30_request(state),
        epoch=getattr(state, "epoch", None) or get_settings().epoch,
        history_start=getattr(state, "history_start_date", None),
    )
    minute_owner: str | None = None
    follow_up = False
    try:
        mode = str(getattr(minute_request, "mode", "") or "")
        if mode in {"example_pool", "all_shsz"}:
            # Minute bars are intentionally never downloaded inside the
            # initialization request.  The complete market backfill starts
            # after the wizard has completed and owns its own low-priority
            # task slot, so a new user can reach the application promptly.
            follow_up = True
            # The old example-pool choice is retained for backwards-compatible
            # form submissions, but after initialization the durable policy is
            # the full low-priority background backfill.  This prevents the
            # nightly maintenance planner from silently shrinking coverage to
            # the sample pool after the detached task completes.
            if mode == "example_pool":
                state.minute30_mode = "all_shsz"
                persist_state = getattr(init_wizard, "save_state", None)
                if callable(persist_state):
                    persist_state(state)
        _update_sync_status(100, "初始化数据下载完成", "初始化数据下载完成", completed=True)
        # The all-market backfill runs as a detached background task after
        # initialization completes; its maintenance catch-up waits for that
        # task to release the shared data-sync slot, so they never race.
        deferred_catch_up = bool(follow_up and app is not None and catch_up)
        await _complete_first_install(app, catch_up=False if deferred_catch_up else catch_up)
        if not follow_up:
            return
        started = _start_all_shsz_follow_up(start, end, catch_up_after=deferred_catch_up)
        if deferred_catch_up and not started:
            _schedule_maintenance_catch_up()
    except BaseException:
        if minute_owner is not None and _minute30_owner_id == minute_owner:
            _release_minute30_owner(minute_owner)
        raise


async def _complete_first_install(app: Any | None, *, catch_up: bool = False) -> None:
    """Mount the maintenance schedule at first-install completion, idempotently.

    A brand-new install reaches the download-complete page without restarting or
    opening System Settings, so the scheduler must be wired here or nothing takes
    over the day's data at 17:35.  Registration is delegated to the same bootstrap
    a normal boot uses, whose app-state marker makes a repeat call idempotent and
    retries a transient failure.  Without an app reference (direct callers) there
    is no runtime to attach to, so nothing is registered.

    ``catch_up`` is set when the wizard downloaded only a recent window (its
    start is later than ``epoch``), so the background maintenance task
    immediately backfills the remaining history instead of waiting for 17:35.
    """
    if app is None:
        logger.debug("首次安装完成时缺少应用引用，跳过调度任务注册")
        return
    from quantide.web.pages.wizard_runtime import bootstrap_runtime_for_initialized_app

    root_app = getattr(getattr(app, "state", None), "root_app", None) or app
    # When the core pipeline already covered the full [epoch, end] window, skip
    # the immediate duplicate catch-up pass and only register the schedule.
    bootstrap_runtime_for_initialized_app(root_app, catch_up=catch_up)
