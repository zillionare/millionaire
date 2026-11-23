"""Shared lifecycle for lazily created background worker pools."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from quantide.service.factor_runs import FactorRunWorker


class WorkerSlotClosed(RuntimeError):
    """A worker was requested after its owner had already begun shutdown."""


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
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether this slot was stopped and awaits an explicit reopen."""
        with self._lock:
            return self._closed

    def ensure(self) -> FactorRunWorker:
        with self._lock:
            if self._closed:
                # Shutdown is terminal.  A catch-up thread that outlived its
                # join budget must not spawn a poller over a config root the
                # process is about to remove.
                raise WorkerSlotClosed("worker slot is closed")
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

    def reopen(self) -> None:
        """Allow a fresh application lifespan to create workers again."""
        with self._lock:
            self._closed = False

    def stop(self) -> None:
        """Stop the running worker but keep the slot reusable."""
        with self._lock:
            worker = self._worker
            self._worker = None
        if worker is not None:
            worker.stop()

    def shutdown(self) -> None:
        """Stop the worker and make further starts fail until ``reopen``."""
        with self._lock:
            self._closed = True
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
        with self._lock:
            if self._scheduled:
                return
            self._scheduled = True
            previous, self._startup_thread = self._startup_thread, None
            # Each lifespan owns its own stop event.  Reusing one event means
            # ``clear()`` would release a catch-up thread from the *previous*
            # lifespan that outlived its join budget, letting it enqueue work
            # and restart a poller under the old config root.
            self._stop = threading.Event()
        if previous is not None and previous is not threading.current_thread():
            previous.join(timeout=10)
        # A new lifespan after stop() must be able to own workers again, so the
        # terminal closed state of the previous lifespan is lifted here.
        from quantide.service.factor_study_worker import reopen_worker as reopen_study_worker
        from quantide.service.factor_tracking_worker import reopen_worker

        reopen_study_worker()
        reopen_worker()
        self._startup(recover)

    def _startup(self, recover: bool) -> None:
        from quantide.service import factor_tracking as ft
        from quantide.service.factor_study_worker import ensure_worker as ensure_study_worker
        from quantide.service.factor_tracking_worker import ensure_worker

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
            shutdown_worker as shutdown_study_worker,
        )
        from quantide.service.factor_tracking_worker import shutdown_worker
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
        # Terminal: a catch-up thread that outlived the join must not recreate a
        # poller or state under the config root being torn down.
        shutdown_study_worker()
        shutdown_worker()
