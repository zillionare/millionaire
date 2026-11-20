"""StrategyLoader imports, reloads and cache publication share one lock."""

from __future__ import annotations

import importlib
import os
import sys
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

import quantide.service.discovery as discovery


class _Rows:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    @property
    def rows(self) -> Iterator[dict[str, object]]:
        return iter(self._rows)


class _FakeDB:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def __getitem__(self, name: str) -> _Rows:
        assert name == "strategy_info"
        return _Rows(self._rows)


@pytest.fixture
def cached_module(tmp_path: Path):
    name = f"_loader_cache_{uuid.uuid4().hex}"
    path = tmp_path / f"{name}.py"
    path.write_text(
        "from quantide.core.strategy import BaseStrategy\n"
        "class CachedStrategy(BaseStrategy):\n"
        "    pass\n",
        encoding="utf-8",
    )
    sys.path.insert(0, str(tmp_path))
    importlib.invalidate_caches()
    try:
        module = importlib.import_module(name)
        yield name, path, module
    finally:
        sys.modules.pop(name, None)
        if str(tmp_path) in sys.path:
            sys.path.remove(str(tmp_path))


def _loader(monkeypatch, name: str) -> tuple[discovery.StrategyLoader, list[str]]:
    rows = [{"module_path": name, "name": "CachedStrategy", "scan_dir": ""}]
    monkeypatch.setattr(discovery, "db", _FakeDB(rows))
    loader = discovery.StrategyLoader()
    reloads: list[str] = []
    real = loader._import_or_reload

    def counted(module_name: str, module: object | None, expected: Path | None = None) -> object:
        reloads.append(module_name)
        return real(module_name, module, expected)

    monkeypatch.setattr(loader, "_import_or_reload", counted)
    return loader, reloads


def test_switching_scan_directory_imports_the_new_file(monkeypatch, tmp_path) -> None:
    """A cached module name must follow the row's current scan directory."""
    name = f"_switch_{uuid.uuid4().hex}"
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / f"{name}.py").write_text(
        "from quantide.core.strategy import BaseStrategy\n"
        "class CachedStrategy(BaseStrategy):\n"
        "    VERSION = 'first'\n",
        encoding="utf-8",
    )
    (second / f"{name}.py").write_text(
        "from quantide.core.strategy import BaseStrategy\n"
        "class CachedStrategy(BaseStrategy):\n"
        "    VERSION = 'second'\n",
        encoding="utf-8",
    )

    row = {"module_path": name, "name": "CachedStrategy", "scan_dir": str(first)}

    class _SwitchDB:
        def __getitem__(self, table: str) -> _Rows:
            assert table == "strategy_info"
            return _Rows([dict(row)])

    monkeypatch.setattr(discovery, "db", _SwitchDB())
    loader = discovery.StrategyLoader()
    try:
        first_class = loader.load_from_cache()["CachedStrategy"]
        assert first_class.VERSION == "first"

        row["scan_dir"] = str(second)
        second_class = loader.load_from_cache()["CachedStrategy"]

        assert second_class.VERSION == "second"
        assert Path(sys.modules[name].__file__).parent == second
    finally:
        sys.modules.pop(name, None)
        for directory in (str(first), str(second)):
            if directory in sys.path:
                sys.path.remove(directory)


def test_unchanged_module_is_not_reloaded_and_changes_remain_visible(
    cached_module, monkeypatch
) -> None:
    name, path, _module = cached_module
    loader, reloads = _loader(monkeypatch, name)

    assert loader.load_from_cache()["CachedStrategy"]
    assert reloads == [name]

    assert loader.load_from_cache()["CachedStrategy"]
    assert reloads == [name]

    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert loader.load_from_cache()["CachedStrategy"]
    assert reloads == [name, name]


def test_concurrent_cache_loads_publish_under_one_lock(cached_module, monkeypatch) -> None:
    name, path, _module = cached_module
    loader, reloads = _loader(monkeypatch, name)
    loader.load_from_cache()
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    barrier = threading.Barrier(6)

    def load() -> None:
        barrier.wait()
        loader.load_from_cache()

    threads = [threading.Thread(target=load) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert reloads == [name, name]
    assert "CachedStrategy" in loader._strategies
