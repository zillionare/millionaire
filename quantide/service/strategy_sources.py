"""Load a user strategy from ``strategy_dir`` by its file stem.

``millionaire strategy init`` and the AI strategy workshop both write
``<strategy_dir>/<strategy_id>.py``.  The backtest and wind-tunnel commands take
that stem, so resolution has to reach the file without requiring the user to
rescan the whole directory first.  The loader is cached by file signature, so
editing the file (or a test rewriting it) yields the new class.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
import threading
from pathlib import Path

from quantide.config.settings import get_strategy_dir
from quantide.core.strategy import BaseStrategy

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[tuple[int, int], type]] = {}


class StrategySourceError(ValueError):
    """The file is missing, unreadable or does not declare exactly one strategy."""


def _signature(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return (stat.st_mtime_ns, stat.st_size)


def _candidate_classes(module: object, module_name: str) -> list[type]:
    return [
        value
        for value in vars(module).values()
        if inspect.isclass(value)
        and issubclass(value, BaseStrategy)
        and value is not BaseStrategy
        and getattr(value, "__module__", "") == module_name
    ]


def _import(path: Path, module_name: str) -> object:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise StrategySourceError(f"无法创建模块 spec：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def load_strategy_source(path: Path, strategy_id: str) -> type:
    """Import one strategy file and return its single ``BaseStrategy`` subclass."""
    module_name = f"quantide_user_strategy_{strategy_id}"
    module = _import(path, module_name)
    candidates = _candidate_classes(module, module_name)
    if not candidates:
        raise StrategySourceError("文件没有定义 BaseStrategy 子类")
    if len(candidates) > 1:
        names = ", ".join(item.__name__ for item in candidates)
        raise StrategySourceError(f"文件定义了多个策略类：{names}")
    return candidates[0]


def user_strategy_path(strategy_id: str) -> Path | None:
    """Return the strategy file for a snake_case stem, or ``None``."""
    if not strategy_id or not strategy_id.replace("_", "").isalnum():
        return None
    if strategy_id != strategy_id.lower():
        return None
    path = Path(get_strategy_dir()) / f"{strategy_id}.py"
    return path if path.is_file() else None


def load_user_strategy(strategy_id: str) -> type | None:
    """Resolve one user strategy file, reusing an unchanged import."""
    path = user_strategy_path(strategy_id)
    if path is None:
        return None
    key = str(path.resolve())
    signature = _signature(path)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    strategy_class = load_strategy_source(path, strategy_id)
    with _LOCK:
        _CACHE[key] = (signature, strategy_class)
    return strategy_class


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


__all__ = [
    "StrategySourceError",
    "clear_cache",
    "load_strategy_source",
    "load_user_strategy",
    "user_strategy_path",
]
