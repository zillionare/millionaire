"""Warm-up starts only on a clean boot and never keeps SQLite past shutdown."""

from __future__ import annotations

import threading
import time

import pytest
from starlette.applications import Starlette

import quantide.core.message as message
import quantide.service.lifecycle as lifecycle
import quantide.web.warmup as warmup_module


def _app(**state) -> Starlette:
    app = Starlette()
    for key, value in state.items():
        setattr(app.state, key, value)
    return app


def test_warmup_requires_the_flag_and_a_clean_start() -> None:
    assert lifecycle.warmup_allowed(_app(warm_cache=True, startup_error=None))
    assert not lifecycle.warmup_allowed(_app(warm_cache=False, startup_error=None))
    assert not lifecycle.warmup_allowed(_app(warm_cache=True, startup_error="boom"))


def test_stop_warmup_reports_a_thread_that_outlives_the_timeout() -> None:
    stop = threading.Event()
    thread = threading.Thread(target=lambda: time.sleep(0.2), daemon=True)
    thread.start()

    assert lifecycle.stop_warmup(thread, stop, timeout=0.01) is True
    assert stop.is_set()
    thread.join(timeout=2)


def test_stop_warmup_joins_a_responsive_thread() -> None:
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, daemon=True)
    thread.start()

    assert lifecycle.stop_warmup(thread, stop, timeout=2) is False
    assert not thread.is_alive()


def test_shutdown_closes_sqlite_even_when_warmup_is_still_running(monkeypatch) -> None:
    app = _app(runtime=None, auth_manager=None)
    closed: list[int] = []
    monkeypatch.setattr(lifecycle, "_component_shutdown_callbacks", lambda modes, app: [])
    monkeypatch.setattr(lifecycle.db, "close", lambda: closed.append(1))
    monkeypatch.setattr(message.msg_hub, "stop", lambda: None)

    slow_stop = threading.Event()
    slow = threading.Thread(target=lambda: time.sleep(0.2), daemon=True)
    slow.start()
    assert lifecycle.stop_warmup(slow, slow_stop, timeout=0.01) is True

    lifecycle.shutdown_components(app)

    assert closed == [1]
    slow.join(timeout=2)


def test_slow_warmup_ignores_a_rebound_database(monkeypatch) -> None:
    """A replacement app may rebind SQLite; warm-up must never read it."""
    from quantide.data import sqlite

    state = {"generation": "before"}
    real_db = sqlite.db

    class _RebindingDB:
        """A stand-in DB whose rebind happens while warm-up is sleeping."""

        @property
        def db(self):
            state["generation"] = "after"
            return real_db.db

    seen: list[str] = []
    started = threading.Event()

    def slow_import(_name: str) -> None:
        started.set()
        time.sleep(0.05)
        seen.append(state["generation"])

    monkeypatch.setattr(warmup_module.importlib, "import_module", slow_import)
    monkeypatch.setattr(sqlite, "db", _RebindingDB())

    thread = warmup_module.start_warmup(stop=threading.Event())
    assert started.wait(timeout=2)
    state["generation"] = "after-rebind"
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert seen == ["after-rebind"] * (
        len(warmup_module.SAFE_WARMUP_MODULES) + len(warmup_module.OPTIONAL_WARMUP_MODULES)
    )
    assert state["generation"] == "after-rebind"


@pytest.mark.parametrize("module_name", ["quantide.data.sqlite", "quantide.service.discovery"])
def test_safe_warmup_allowlist_has_no_storage_or_discovery_modules(module_name: str) -> None:
    assert module_name not in warmup_module.SAFE_WARMUP_MODULES
