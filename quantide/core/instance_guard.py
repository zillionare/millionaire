"""Kernel-backed single-instance ownership that survives stale PID files.

On POSIX the instance lock is acquired with a read-only descriptor and one
non-blocking ``flock``; an existing lock file is never truncated, rewritten or
unlinked, and a missing one is created only as empty app-owned scaffolding. The
lock is retained until process exit, so it also spans the whole service runtime.

The PID file is diagnostic only. It is published after the caller has finished
its post-lock checks, so a refused startup does not create or overwrite one.
"""

from __future__ import annotations

import atexit
import contextlib
import os
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock, Timeout

from quantide.core.atomic_files import atomic_path
from quantide.core.kernel_lock import HeldLock, LockBusy, LockUnavailable, hold_lock

_ACTIVE: dict[Path, InstanceGuard] = {}


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat(follow_symlinks=False)
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


@dataclass
class InstanceGuard:
    """One process-lifetime instance lock and its optional diagnostic PID."""

    pid_path: Path
    lock_path: Path
    lock: HeldLock | FileLock
    created_parent: bool
    parent_identity: tuple[int, int] | None = None
    released: bool = False
    pid_written: bool = False
    pid_created: bool = False
    pid_identity: tuple[int, int] | None = None
    pid_content: bytes | None = None

    def publish_pid(self) -> None:
        """Write the diagnostic PID exactly once, after lock-owned checks."""
        if self.released or self.pid_written:
            return
        existed = self.pid_path.exists() or self.pid_path.is_symlink()
        content = str(os.getpid()).encode("ascii")
        with atomic_path(self.pid_path) as temporary:
            temporary.write_bytes(content)
        self.pid_written = True
        self.pid_created = not existed
        self.pid_identity = _identity(self.pid_path)
        self.pid_content = content

    def release(self) -> None:
        """Release the lock, removing only objects this guard created.

        No entry is removed merely because its name looks app-owned. The
        diagnostic PID is removed only when this guard wrote it, the path still
        names that same inode and the bytes are still exactly what this guard
        wrote. The lock file is removed by :class:`HeldLock` only when this call
        created it and the path still names that same, still-empty inode. A
        directory is removed only when this call created it and it is empty
        afterwards, so another participant's session key or lock keeps it.
        """
        if self.released:
            return
        self.released = True
        _ACTIVE.pop(self.pid_path, None)
        parent = self.pid_path.parent
        parent_unchanged = not self.created_parent or (self.parent_identity == _identity(parent))
        if parent_unchanged:
            self._remove_own_pid()
        self.lock.release()
        if parent_unchanged and self.created_parent:
            self._remove_created_parent_if_empty()

    def _remove_own_pid(self) -> None:
        if not self.pid_written or not self.pid_created or self.pid_content is None:
            return
        if self.pid_identity != _identity(self.pid_path):
            return
        try:
            if self.pid_path.read_bytes() != self.pid_content:
                return
        except OSError:
            return
        with contextlib.suppress(OSError):
            self.pid_path.unlink()

    def _remove_created_parent_if_empty(self) -> None:
        """Remove the parent only when this call created it and it is empty."""
        parent = self.pid_path.parent
        try:
            if any(True for _ in parent.iterdir()):
                return
        except OSError:
            return
        with contextlib.suppress(OSError):
            parent.rmdir()


def _busy(product_name: str) -> RuntimeError:
    return RuntimeError(f"{product_name} 已经在运行，请先停止已有服务。")


def _acquire_platform_lock(lock_path: Path, product_name: str) -> HeldLock | FileLock:
    """Take the one non-blocking lock primitive for this platform."""
    if os.name != "nt":
        try:
            return hold_lock(lock_path, create=True)
        except LockBusy as error:
            raise _busy(product_name) from error
        except LockUnavailable as error:
            raise RuntimeError("无法获取实例锁，拒绝启动") from error
    # pragma: no cover - Windows only
    file_lock = FileLock(str(lock_path), timeout=0)
    try:
        file_lock.acquire()
    except Timeout as error:
        raise _busy(product_name) from error
    except OSError as error:
        raise RuntimeError("无法获取实例锁，拒绝启动") from error
    return file_lock


def _reused_guard(target: Path, *, publish_pid: bool) -> InstanceGuard | None:
    """Return this process's live guard for the same path, if any."""
    existing = _ACTIVE.get(target)
    if existing is None or existing.released:
        return None
    if publish_pid:
        existing.publish_pid()
    return existing


def acquire_instance_guard(
    pid_path: Path,
    product_name: str,
    *,
    publish_pid: bool = True,
) -> InstanceGuard:
    """Acquire the lifetime instance lock without waiting or rewriting it."""
    target = Path(pid_path).expanduser().absolute()
    reused = _reused_guard(target, publish_pid=publish_pid)
    if reused is not None:
        return reused

    parent = target.parent
    created_parent = not (parent.exists() or parent.is_symlink())
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = Path(str(target) + ".lock")
    guard = InstanceGuard(
        pid_path=target,
        lock_path=lock_path,
        lock=_acquire_platform_lock(lock_path, product_name),
        created_parent=created_parent,
        parent_identity=_identity(parent) if created_parent else None,
    )
    _ACTIVE[target] = guard
    try:
        if publish_pid:
            guard.publish_pid()
    except BaseException:
        guard.release()
        raise
    atexit.register(guard.release)
    return guard


def live_guard(pid_path: Path) -> InstanceGuard | None:
    """Return this process's currently held guard for ``pid_path``, if any."""
    target = Path(pid_path).expanduser().absolute()
    guard = _ACTIVE.get(target)
    if guard is None or guard.released:
        return None
    return guard


def release_instance_guard(pid_path: Path) -> None:
    """Release this process's guard for ``pid_path`` if it still owns it."""
    guard = live_guard(pid_path)
    if guard is not None:
        guard.release()


__all__ = [
    "InstanceGuard",
    "acquire_instance_guard",
    "live_guard",
    "release_instance_guard",
]
