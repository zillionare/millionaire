"""Application-owned task recovery and orderly component shutdown."""

import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import ModuleType

from loguru import logger
from starlette.applications import Starlette

from quantide.data.sqlite import db


def _component_shutdown_callbacks(modes: ModuleType, app: Starlette) -> list[Callable[[], object]]:
    """Component shutdown callbacks."""
    from quantide.core.scheduler import scheduler
    from quantide.service.data_readiness import data_readiness_monitor
    from quantide.service.data_sync import data_sync_service
    from quantide.service.factor_tracking import factor_tracking_service
    from quantide.service.limit_price_refresher import limit_price_refresher
    from quantide.service.market_data_hub import market_data_hub
    from quantide.service.minute_bar_aggregator import minute_bar_aggregator
    from quantide.service.optimization_tasks import shutdown_optimizations
    from quantide.service.preopen import preopen
    from quantide.service.quote_monitor import quote_monitor

    publisher = modes._quote_publisher
    callbacks = [
        scheduler.pause,
        data_sync_service.cancel,
        shutdown_optimizations,
        app.state.strategy_runtime_manager.shutdown,
        data_readiness_monitor.stop,
        factor_tracking_service.stop,
        limit_price_refresher.stop,
        preopen.stop,
        lambda: scheduler.stop(wait=True),
        quote_monitor.stop,
        minute_bar_aggregator.stop,
        market_data_hub.stop,
    ]
    if publisher is not None:
        callbacks.insert(0, publisher.stop)
    return callbacks


def recover_interrupted_tasks() -> None:
    """Retain progress and expose interrupted work instead of stale running badges."""
    # The previous process cannot complete these rounds. Keep awaiting-input
    # sessions and independent quote observations intact.
    if "ai_studio_sessions" in db.table_names():
        with db.db.conn as connection:
            connection.execute(
                "UPDATE ai_studio_sessions SET status = CASE status "
                "WHEN 'cancelling' THEN 'cancelled' ELSE 'failed' END "
                "WHERE status IN ('running', 'cancelling')"
            )
    tables = {
        "data_sync_tasks": "服务重启中断，可从已完成阶段继续",
        "optimization_runs": "服务重启中断，已保存完成结果",
    }
    for table, message in tables.items():
        if table not in db.table_names():
            continue
        with db.db.conn:
            db.db.conn.execute(
                f"UPDATE {table} SET status='interrupted', error=? "
                "WHERE status IN ('pending', 'running')",
                (message,),
            )


def shutdown_components(app: Starlette) -> None:
    """Attempt every cleanup even when an individual component fails."""
    from quantide.core.message import msg_hub
    from quantide.core.runtime import modes

    callbacks = _component_shutdown_callbacks(modes, app)
    runtime = app.state.runtime
    app.state.runtime_services_started = False
    # The next lifespan (or a wizard completion) must register its own jobs
    # against the scheduler instance it starts; this lifespan's registrations
    # go away with ``scheduler.stop``.
    app.state.scheduler_jobs_started = False
    if runtime is not None:
        for item in runtime.registry.list():
            broker = runtime.registry.get(item["kind"], item["id"])
            close = getattr(broker, "close", None)
            if callable(close):
                callbacks.append(close)
    auth = getattr(app.state, "auth_manager", None)
    if auth is not None:
        callbacks.append(auth.close)
    callbacks.extend([msg_hub.stop, db.close])
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.exception("服务组件停止失败: {}", callback)
    modes._quote_publisher = None


def start_runtime_services(app: Starlette, *, catch_up: bool = True) -> bool:
    """Start long-lived workers only for an app whose lifespan is active.

    Creating an app must not leave scheduler or factor-run threads polling a
    config directory that the next test or embedded app is about to replace.

    Each completed step is recorded on ``app.state`` so a retry after a
    transient failure only repeats the step that failed; ``app.state.
    runtime_services_error`` keeps that failure available to the caller instead
    of reporting success after a warning log. Returns True when every runtime
    service is running.  ``catch_up`` is False for a first-install handoff,
    which has just run the pipeline itself and must not schedule an immediate
    duplicate maintenance pass.
    """
    runtime = getattr(app.state, "runtime", None)
    if runtime is None or getattr(app.state, "startup_error", None):
        from quantide.core.scheduler import scheduler
        from quantide.service.factor_tracking import factor_tracking_service

        app.state.runtime_services_started = False
        scheduler.stop(wait=True)
        factor_tracking_service.stop()
        return False
    if getattr(app.state, "runtime_services_started", False) is True:
        return True
    from quantide.service.data_readiness import data_readiness_monitor
    from quantide.service.quote_observation import observation

    data_readiness_monitor.start()
    try:
        from quantide.service.factor_tracking import factor_tracking_service

        # Subscribe before catch-up maintenance is scheduled so pending quote
        # observations and the first completion event cannot be missed.
        observation.start()
        if not getattr(app.state, "scheduler_jobs_started", False):
            from quantide.web.pages.system.jobs import _init_scheduler_jobs

            # Keep the default call shape for embedders/tests that patch the
            # registrar with a zero-argument callable; only the first-install
            # handoff opts out of the one-shot catch-up pass.
            if catch_up:
                _init_scheduler_jobs()
            else:
                _init_scheduler_jobs(catch_up=False)
            app.state.scheduler_jobs_started = True
        recover = bool(getattr(app.state, "enforce_single_instance", False))
        factor_tracking_service.start(recover=recover)
        app.state.runtime_services_started = True
        app.state.runtime_services_error = None
        return True
    except Exception as exc:
        observation.shutdown()
        app.state.runtime_services_error = str(exc)
        logger.exception("定时任务注册失败: {}", exc)
        return False


def warmup_allowed(app: Starlette) -> bool:
    """Warm-up is safe without database access, but not after a boot failure."""
    return bool(
        getattr(app.state, "warm_cache", False) and not getattr(app.state, "startup_error", None)
    )


def stop_warmup(
    warmup: threading.Thread | None,
    stop: threading.Event | None,
    *,
    timeout: float = 5.0,
) -> bool:
    """Signal warm-up, join it, and report whether it is still running."""
    if warmup is None:
        return False
    if stop is not None:
        stop.set()
    warmup.join(timeout=timeout)
    return warmup.is_alive()


@asynccontextmanager
async def application_lifespan(app: Starlette) -> AsyncIterator[None]:
    """Wire process ownership to ASGI lifespan, including shutdown on SIGTERM."""
    from quantide.core.message import msg_hub

    msg_hub.start()
    warmup: threading.Thread | None = None
    warmup_stop: threading.Event | None = None
    try:
        auth = getattr(app.state, "auth_manager", None)
        if auth is not None:
            auth.reopen()
        start_runtime_services(app)
        if warmup_allowed(app):
            from quantide.web.warmup import start_warmup

            warmup_done = threading.Event()
            warmup_stop = threading.Event()
            app.state.warmup_done = warmup_done
            warmup = start_warmup(warmup_done, stop=warmup_stop)
        yield
    finally:
        from quantide.service.background import stop_background
        from quantide.web.pages.wizard_sync import stop_wizard_sync

        await stop_wizard_sync()
        alive = stop_warmup(warmup, warmup_stop)
        if alive:
            logger.warning("页面缓存预热未在关闭前结束；它只导入第三方库，数据库照常关闭")
        # A studio round persists cards into this app's profile; stop and join
        # it before the background drain and component shutdown close that
        # database, otherwise a late write lands on a removed profile.
        from quantide.service.ai_agent import shutdown_agent_rounds
        from quantide.service.quote_observation import observation

        observation.shutdown()
        lingering = shutdown_agent_rounds()
        if lingering:
            logger.warning("AI 工坊轮次未在关闭前结束: {}", ", ".join(lingering))
        # Scheduled jobs may be running against this app's database; drain
        # them before any background task or component shutdown closes it.
        await stop_background()
        shutdown_components(app)
