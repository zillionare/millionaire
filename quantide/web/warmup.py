"""Pre-import heavy third-party dependencies after the service starts.

Rendering the first strategy page imports a fixed set of third-party
libraries.  A daemon thread can pre-import them without touching any project
module, so a slow or missing optional ML dependency can never read the
database, scan user strategies or build layout state.  The first page still
imports whatever the database lists; warm-up only removes shared dependency
cost.

Every step is best-effort: a failure only means that page loads lazily exactly
as it did before.
"""

from __future__ import annotations

import importlib
import threading
import time
from collections.abc import Callable, Sequence

from loguru import logger

Step = tuple[str, Callable[[], object]]

#: Third-party roots actually imported on the cold first-page path.  They are
#: pure library imports: no ``quantide`` module, database, discovery scan,
#: runtime manager or layout call is involved.
SAFE_WARMUP_MODULES: tuple[str, ...] = (
    "arrow",
    "numpy",
    "pandas",
    "polars",
)

#: Optional ML extras.  Missing wheels are expected in the community install
#: and only affect the training path, never page availability.
OPTIONAL_WARMUP_MODULES: tuple[str, ...] = (
    "lightgbm",
    "sklearn",
)


def _warm_builtin_imports() -> None:
    for module_name in SAFE_WARMUP_MODULES:
        importlib.import_module(module_name)
    for module_name in OPTIONAL_WARMUP_MODULES:
        try:
            importlib.import_module(module_name)
        except ModuleNotFoundError:
            logger.debug("可选机器学习依赖未安装，跳过预热：{}", module_name)
        except Exception:
            logger.warning("可选机器学习依赖预热失败：{}", module_name, exc_info=True)


_STEPS: tuple[Step, ...] = (("third-party imports", _warm_builtin_imports),)


def warm_page_caches(
    steps: Sequence[Step] | None = None,
    *,
    stop: threading.Event | None = None,
) -> list[str]:
    """Run each warm-up step once, returning the labels that failed.

    ``stop`` is checked before each step so shutdown does not leave a daemon
    thread doing avoidable work after the application has stopped.
    """
    failures: list[str] = []
    for label, step in steps if steps is not None else _STEPS:
        if stop is not None and stop.is_set():
            logger.info("页面缓存预热已停止（{} 未执行）", label)
            break
        started = time.perf_counter()
        try:
            step()
        except Exception:
            logger.exception("页面缓存预热失败（{}），首个页面将按需加载", label)
            failures.append(label)
        else:
            logger.info("页面缓存预热完成（{}）: {:.2f}s", label, time.perf_counter() - started)
    return failures


def start_warmup(
    done: threading.Event | None = None,
    *,
    stop: threading.Event | None = None,
) -> threading.Thread:
    """Warm safe imports without delaying startup or the first request."""

    def _run() -> None:
        try:
            warm_page_caches(stop=stop)
        except Exception:
            logger.exception("页面缓存预热中止，首个页面将按需加载")
        finally:
            if done is not None:
                done.set()

    thread = threading.Thread(target=_run, name="web-warmup", daemon=True)
    thread.start()
    return thread


__all__ = [
    "OPTIONAL_WARMUP_MODULES",
    "SAFE_WARMUP_MODULES",
    "start_warmup",
    "warm_page_caches",
]
