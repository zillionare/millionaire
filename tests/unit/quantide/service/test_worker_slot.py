"""Worker slots retire the old store before polling a new app root."""

from __future__ import annotations

from pathlib import Path

from quantide.service.worker_slot import WorkerSlot


class _Store:
    def __init__(self, path: Path) -> None:
        self.path = path


class _Worker:
    def __init__(self, path: Path) -> None:
        self.store = _Store(path)
        self.starts = 0
        self.stops = 0

    def start(self) -> None:
        self.starts += 1

    def stop(self) -> None:
        self.stops += 1


def test_same_path_reuses_and_restarts_one_worker(tmp_path: Path) -> None:
    created: list[_Worker] = []

    def factory() -> _Worker:
        worker = _Worker(tmp_path / "runs.sqlite")
        created.append(worker)
        return worker

    slot = WorkerSlot(lambda: tmp_path / "runs.sqlite", factory)
    first = slot.ensure()
    second = slot.ensure()

    assert first is second
    assert first.starts == 2
    assert first.stops == 0


def test_changing_path_stops_the_old_worker_before_starting_a_new_one(tmp_path: Path) -> None:
    current = [tmp_path / "a"]
    created: list[_Worker] = []

    def factory() -> _Worker:
        worker = _Worker(current[0] / "runs.sqlite")
        created.append(worker)
        return worker

    slot = WorkerSlot(lambda: current[0] / "runs.sqlite", factory)
    first = slot.ensure()
    current[0] = tmp_path / "b"
    second = slot.ensure()

    assert second is not first
    assert first.stops == 1
    assert first.starts == 1
    assert second.starts == 1
    assert second.store.path == tmp_path / "b" / "runs.sqlite"


def test_stop_retires_the_current_worker_once(tmp_path: Path) -> None:
    created: list[_Worker] = []

    def factory() -> _Worker:
        worker = _Worker(tmp_path / "runs.sqlite")
        created.append(worker)
        return worker

    slot = WorkerSlot(lambda: tmp_path / "runs.sqlite", factory)
    worker = slot.ensure()
    slot.stop()
    slot.stop()

    assert worker.stops == 1
