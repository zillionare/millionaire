"""Shared lifecycle for lazily created background worker pools."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from quantide.service.factor_runs import FactorRunWorker


class WorkerSlot:
    """Create one worker per store path and restart it after root changes."""

    def __init__(
        self,
        path: Callable[[], Path],
        factory: Callable[[], FactorRunWorker],
    ) -> None:
        self._path = path
        self._factory = factory
        self._lock = threading.RLock()
        self._worker: FactorRunWorker | None = None

    def ensure(self) -> FactorRunWorker:
        with self._lock:
            path = self._path()
            current = self._worker
            if current is not None and current.store.path != path:
                # A new app root must retire the old worker before it can
                # poll a temporary directory that is about to be removed.
                self._worker = None
                current.stop()
            if self._worker is None:
                self._worker = self._factory()
            self._worker.start()
            return self._worker

    def stop(self) -> None:
        with self._lock:
            worker = self._worker
            self._worker = None
        if worker is not None:
            worker.stop()


class TrackingService:
    """Own the daily job, startup catch-up thread and worker slots."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scheduled = False
        self._stop = threading.Event()
        self._startup_thread: threading.Thread | None = None

    def start(self, *, recover: bool = True) -> None:
        self._stop.clear()
        with self._lock:
            if self._scheduled:
                return
            self._scheduled = True
        self._startup(recover)

    def _startup(self, recover: bool) -> None:
        from quantide.service import factor_tracking as ft

        ft.scheduler.add_job(
            ft.trigger_refresh_all,
            "cron",
            hour=18,
            minute=45,
            id="factor_tracking_daily",
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=None,
            name="factor_tracking.daily",
        )
        from quantide.service.factor_study_worker import ensure_worker as ensure_study_worker
        from quantide.service.factor_tracking_worker import ensure_worker

        ft._warm_summaries()
        ensure_worker()
        ensure_study_worker()
        if recover:
            start = threading.Thread(
                target=ft._startup_catch_up,
                args=(self._stop,),
                daemon=True,
                name="factor-tracking-catch-up",
            )
            self._startup_thread = start
            start.start()

    def stop(self) -> None:
        from quantide.service import factor_tracking as ft
        from quantide.service.factor_study_worker import (
            stop_worker as stop_study_worker,
        )
        from quantide.service.factor_tracking_worker import stop_worker
        from quantide.service.scheduled_jobs import remove_owned_jobs

        with self._lock:
            scheduled = self._scheduled
            self._scheduled = False
        if scheduled:
            remove_owned_jobs(self, ft.scheduler, ("factor_tracking_daily",))
        self._stop.set()
        thread, self._startup_thread = self._startup_thread, None
        if thread is not None and thread is not threading.current_thread():
            # Let catch-up finish before workers are stopped; otherwise it can
            # enqueue another run and start a worker after this method returns.
            thread.join(timeout=10)
        stop_study_worker()
        stop_worker()
