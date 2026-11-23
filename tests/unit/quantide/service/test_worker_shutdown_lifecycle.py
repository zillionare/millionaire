"""Shutdown is terminal: nothing may restart factor workers after ``stop()``.

A daemon catch-up thread can outlive ``TrackingService.stop()``'s join budget.
If it then calls ``enqueue()``/``ensure_worker()``, a brand-new poller is created
against the config root the process is tearing down: in the Web e2e harness that
raced ``TemporaryDirectory`` cleanup (``OSError: Directory not empty``), and in a
live process it would keep running factor jobs after the app shut its database.

These tests drive the exact sequence with events instead of sleeps.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from quantide.service import factor_study_worker, factor_tracking_worker
from quantide.service.worker_slot import WorkerSlot, WorkerSlotClosed


def _pollers() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("factor-run")]


def _shut_down() -> None:
    """Terminal shutdown, the way ``TrackingService.stop()`` does it."""
    factor_study_worker.shutdown_worker()
    factor_tracking_worker.shutdown_worker()


def _reset() -> None:
    """Test-local reset: release workers but leave the slots reusable."""
    factor_study_worker.stop_worker()
    factor_tracking_worker.stop_worker()
    factor_study_worker.reopen_worker()
    factor_tracking_worker.reopen_worker()


@pytest.fixture(autouse=True)
def _isolated_slots():
    _reset()
    yield
    _reset()


def test_stopped_slot_refuses_to_start_a_worker() -> None:
    created: list[str] = []

    def factory():
        created.append("worker")
        raise AssertionError("factory must not run after stop")

    slot = WorkerSlot(lambda: Path("/nonexistent/runs.sqlite"), factory)
    slot.shutdown()

    assert slot.closed is True
    with pytest.raises(WorkerSlotClosed):
        slot.ensure()
    assert created == []


def test_reopen_allows_a_new_lifespan_to_own_workers() -> None:
    class _Worker:
        def __init__(self) -> None:
            self.store = object()
            self.started = 0

        def start(self) -> None:
            self.started += 1

        def stop(self) -> None:
            pass

    worker = _Worker()
    slot = WorkerSlot(lambda: Path("/nonexistent/runs.sqlite"), lambda: worker)

    slot.shutdown()
    with pytest.raises(WorkerSlotClosed):
        slot.ensure()

    slot.reopen()
    assert slot.ensure() is worker
    assert worker.started == 1


def test_late_catch_up_after_stop_cannot_restart_workers(tmp_path, monkeypatch) -> None:
    """Deterministic replay of the shutdown race that broke Web teardown."""
    from quantide.service import factor_tracking as ft

    monkeypatch.setattr(ft, "load_profile", lambda factor_id: pytest.fail("must not enqueue"))
    monkeypatch.setattr(ft, "_needs_backfill", lambda: True)

    _shut_down()

    done = threading.Event()
    errors: list[BaseException] = []

    def late_catch_up() -> None:
        try:
            ft._startup_catch_up(threading.Event())  # no stop set: worst case
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=late_catch_up, name="factor-tracking-catch-up")
    thread.start()
    done.wait(timeout=30)
    thread.join(timeout=5)

    assert errors == []
    assert _pollers() == []


def test_late_enqueue_after_stop_creates_nothing(monkeypatch) -> None:
    from quantide.service import factor_tracking as ft

    monkeypatch.setattr(ft, "load_profile", lambda factor_id: pytest.fail("must not load"))
    monkeypatch.setattr(
        factor_tracking_worker, "run_store", lambda: pytest.fail("must not touch the store")
    )

    _shut_down()

    assert factor_tracking_worker.enqueue(["bias_5"], lookback="1y") == []
    assert _pollers() == []


def test_shutdown_during_recover_interrupted_blocks_the_late_tail(monkeypatch) -> None:
    """Replay the real race: stop while catch-up is inside ``_recover_interrupted``."""
    from quantide.service import factor_tracking as ft

    entered = threading.Event()
    release = threading.Event()
    enqueued: list[str] = []

    def blocked_recover() -> None:
        entered.set()
        assert release.wait(timeout=30)

    monkeypatch.setattr(ft, "_recover_interrupted", blocked_recover)
    monkeypatch.setattr(ft, "_needs_backfill", lambda: True)
    monkeypatch.setattr(
        ft, "trigger_refresh_all", lambda **kwargs: enqueued.append("refresh")
    )

    done = threading.Event()
    errors: list[BaseException] = []
    stop = threading.Event()

    def catch_up() -> None:
        try:
            ft._startup_catch_up(stop)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=catch_up, name="factor-tracking-catch-up")
    thread.start()
    assert entered.wait(timeout=30)

    # Shut down while the catch-up thread is still parked in recovery.  The
    # service's stop event is what the real lifespan thread holds.
    stop.set()
    _shut_down()
    release.set()

    assert done.wait(timeout=5) is True
    thread.join(timeout=5)
    assert errors == []
    assert enqueued == []
    assert _pollers() == []


def test_old_catch_up_thread_is_not_released_by_a_new_lifespan(monkeypatch) -> None:
    """A new lifespan gets a fresh stop event; the stale thread stays stopped."""
    from quantide.service import factor_tracking as ft

    service = ft.factor_tracking_service
    before = service._stop

    enqueued: list[str] = []
    monkeypatch.setattr(ft, "_recover_interrupted", lambda: None)
    monkeypatch.setattr(ft, "_needs_backfill", lambda: True)
    monkeypatch.setattr(ft, "trigger_refresh_all", lambda **kwargs: enqueued.append("refresh"))
    monkeypatch.setattr(service, "_startup", lambda recover: None)

    service.stop()
    service.start(recover=False)

    assert service._stop is not before, "start() must not reuse the stopped event"
    assert before.is_set(), "the old lifespan's event must stay set"

    # The old thread would have bailed out on its own event; clearing a shared
    # event would have let it run ``_needs_backfill`` and enqueue work.
    ft._startup_catch_up(before)
    assert enqueued == []
    service.stop()
