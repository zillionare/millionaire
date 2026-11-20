"""First-page warm-up is best-effort and only imports third-party libraries."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

from quantide.web import warmup


def test_warm_page_caches_runs_every_step() -> None:
    ran: list[str] = []

    failures = warmup.warm_page_caches(
        [
            ("one", lambda: ran.append("one")),
            ("two", lambda: ran.append("two")),
        ]
    )

    assert ran == ["one", "two"]
    assert failures == []


def test_a_failing_step_does_not_stop_the_rest() -> None:
    ran: list[str] = []

    def boom() -> None:
        raise RuntimeError("data source not ready")

    failures = warmup.warm_page_caches(
        [
            ("bad", boom),
            ("good", lambda: ran.append("good")),
        ]
    )

    assert failures == ["bad"]
    assert ran == ["good"]


def test_start_warmup_signals_completion(monkeypatch) -> None:
    monkeypatch.setattr(warmup, "warm_page_caches", lambda *args, **kwargs: [])
    done = threading.Event()

    thread = warmup.start_warmup(done)
    thread.join(timeout=5)

    assert done.is_set()
    assert not thread.is_alive()


def test_start_warmup_signals_completion_even_when_warming_crashes(monkeypatch) -> None:
    def crash(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(warmup, "warm_page_caches", crash)
    done = threading.Event()

    thread = warmup.start_warmup(done)
    thread.join(timeout=5)

    assert done.is_set()
    assert not thread.is_alive()


def test_stop_event_skips_remaining_steps() -> None:
    stop = threading.Event()
    ran: list[str] = []

    def first() -> None:
        ran.append("one")
        stop.set()

    failures = warmup.warm_page_caches(
        [("one", first), ("two", lambda: ran.append("two"))],
        stop=stop,
    )

    assert ran == ["one"]
    assert failures == []


def test_default_warmup_only_imports_third_party_modules(monkeypatch) -> None:
    imported: list[str] = []
    monkeypatch.setattr(
        warmup.importlib,
        "import_module",
        lambda name: imported.append(name) or None,
    )

    assert warmup.warm_page_caches() == []
    assert imported == [
        *warmup.SAFE_WARMUP_MODULES,
        *warmup.OPTIONAL_WARMUP_MODULES,
    ]
    assert all(not name.startswith("quantide") for name in imported)


def test_missing_optional_ml_dependency_is_not_a_warmup_failure(monkeypatch) -> None:
    imported: list[str] = []
    missing = set(warmup.OPTIONAL_WARMUP_MODULES)
    optional = warmup.OPTIONAL_WARMUP_MODULES

    def import_module(name: str) -> None:
        imported.append(name)
        if name in missing:
            raise ModuleNotFoundError(name)

    monkeypatch.setattr(warmup, "OPTIONAL_WARMUP_MODULES", optional)
    monkeypatch.setattr(warmup.importlib, "import_module", import_module)

    assert warmup.warm_page_caches() == []
    assert imported == [*warmup.SAFE_WARMUP_MODULES, *optional]


def test_default_warmup_does_not_use_strategy_cache_or_database(monkeypatch) -> None:
    from quantide.service import discovery

    calls: list[str] = []
    monkeypatch.setattr(
        discovery.strategy_loader,
        "ensure_builtin_strategies",
        lambda: calls.append("ensure"),
    )
    monkeypatch.setattr(
        discovery.strategy_loader,
        "load_from_cache",
        lambda: calls.append("load"),
    )
    monkeypatch.setattr(warmup.importlib, "import_module", lambda name: None)

    assert warmup.warm_page_caches() == []
    assert calls == []


def test_warmup_list_is_on_the_real_first_page_cold_import_path() -> None:
    """Guard the allowlist against documenting dependencies the page never uses."""
    root = Path(__file__).resolve().parents[4]
    script = (
        "import json, sys\n"
        "import quantide.web.pages.strategy  # noqa: F401\n"
        "roots = sorted({name.split('.')[0] for name in sys.modules})\n"
        "print(json.dumps(roots))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    roots = set(json.loads(result.stdout.strip().splitlines()[-1]))
    assert set(warmup.SAFE_WARMUP_MODULES) <= roots


def test_cold_process_warmup_never_loads_project_state_or_sqlite() -> None:
    """A fresh interpreter proves warm-up touches no quantide module at all."""
    root = Path(__file__).resolve().parents[4]
    script = (
        "import json, sqlite3, sys\n"
        "import quantide.web.warmup as warmup\n"
        "before = set(sys.modules)\n"
        "opened = []\n"
        "real_connect = sqlite3.connect\n"
        "def spy_connect(*args, **kwargs):\n"
        "    opened.append(args[0] if args else '<kw>')\n"
        "    return real_connect(*args, **kwargs)\n"
        "sqlite3.connect = spy_connect\n"
        "failures = warmup.warm_page_caches()\n"
        "sqlite3.connect = real_connect\n"
        "added = sorted(\n"
        "    name for name in set(sys.modules) - before\n"
        "    if name == 'quantide' or name.startswith('quantide.')\n"
        ")\n"
        "print(json.dumps({\n"
        "    'failures': failures,\n"
        "    'added': added,\n"
        "    'sqlite_opened': opened,\n"
        "    'registry': 'quantide.factors.registry' in sys.modules,\n"
        "    'sqlite': 'quantide.data.sqlite' in sys.modules,\n"
        "    'discovery': 'quantide.service.discovery' in sys.modules,\n"
        "    'strategies': any(n.startswith('quantide.strategies') for n in sys.modules),\n"
        "}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])

    assert payload["failures"] == []
    assert payload["added"] == []
    assert payload["sqlite_opened"] == []
    assert payload["registry"] is False
    assert payload["sqlite"] is False
    assert payload["discovery"] is False
    assert payload["strategies"] is False


def test_start_warmup_passes_stop_and_exits(monkeypatch) -> None:
    seen: list[threading.Event | None] = []
    stop = threading.Event()
    done = threading.Event()

    def blocking(*args, **kwargs) -> list[str]:
        seen.append(kwargs["stop"])
        kwargs["stop"].wait(timeout=5)
        return []

    monkeypatch.setattr(warmup, "warm_page_caches", blocking)
    thread = warmup.start_warmup(done, stop=stop)
    stop.set()
    thread.join(timeout=2)

    assert seen == [stop]
    assert done.is_set()
    assert not thread.is_alive()
