"""Keep the BaoStock SDK's single global socket under one owner, including retries."""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from importlib import import_module

from filelock import FileLock

from quantide.config.paths import temporary_runtime_dir

_LOCAL = threading.local()
MAX_BATCH_QUERIES = 32
MAX_BATCH_SECONDS = 30.0


def user_socket_lock() -> FileLock:
    """Coordinate CLI and background processes even with separate local profiles."""
    root = temporary_runtime_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(root / "baostock-socket.lock", timeout=60)


def close_sdk_socket() -> None:
    """SDK 0.9.4 can return early on login/logout errors without closing the socket."""
    context = import_module("baostock.common.context")
    socket = getattr(context, "default_socket", None)
    if socket is not None:
        with suppress(OSError):
            socket.close()
        vars(context)["default_socket"] = None


class _Batch:
    def __init__(self) -> None:
        self.stack = ExitStack()
        self.owner: object | None = None
        self.calls = 0
        self.started = 0.0

    def release(self) -> None:
        self.owner = None
        self.stack.close()

    def acquire(self, owner: object, connect: Callable[[], AbstractContextManager[None]]) -> None:
        expired = time.monotonic() - self.started >= MAX_BATCH_SECONDS
        if self.owner is not owner or self.calls >= MAX_BATCH_QUERIES or expired:
            if self.owner is not None:
                self.release()
                # Allow another FileLock waiter a polling interval between batches.
                time.sleep(0.1)
            self.stack.enter_context(connect())
            self.owner = owner
            self.calls = 0
            self.started = time.monotonic()
        self.calls += 1


@contextmanager
def baostock_batch() -> Iterator[None]:
    """Reuse only on this worker, lazily, so other providers never open a BaoStock session."""
    if getattr(_LOCAL, "batch", None) is not None:
        yield
        return
    batch = _LOCAL.batch = _Batch()
    try:
        yield
    finally:
        del _LOCAL.batch
        batch.release()


@contextmanager
def borrow_session(
    owner: object, connect: Callable[[], AbstractContextManager[None]]
) -> Iterator[None]:
    batch: _Batch | None = getattr(_LOCAL, "batch", None)
    if batch is None:
        with connect():
            yield
        return
    batch.acquire(owner, connect)
    try:
        yield
    except BaseException:
        batch.release()
        raise
