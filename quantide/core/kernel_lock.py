"""POSIX kernel locks that never truncate, rewrite or unlink a foreign file.

The lock file is opened without ``O_TRUNC`` and locked with one non-blocking
``flock``. A missing file may be created as empty app-owned scaffolding; it is
removed again only when this call created it, the path still names that same
inode and the file is still empty. An existing file is never rewritten and is
never unlinked, even when it is a foreign replacement.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_LOCK_BUSY = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}
_WINDOWS_LOCK_BUSY_ERRORS = {32, 33}


class LockBusy(Exception):
    """Another process holds the kernel lock."""


class LockUnavailable(Exception):
    """The path cannot be opened, locked or verified as a regular file."""


def _is_busy_error(error: OSError) -> bool:
    if error.errno in _LOCK_BUSY:
        return True
    if sys.platform == "win32":  # pragma: no cover - Windows only
        return (
            error.errno == errno.EDEADLK
            or getattr(error, "winerror", None) in _WINDOWS_LOCK_BUSY_ERRORS
        )
    return False


def _lock_fd(descriptor: int) -> None:
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(descriptor: int) -> None:
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_UN)


def _can_unlink_own_scaffolding(path: Path, opened: os.stat_result) -> bool:
    current = path.stat(follow_symlinks=False)
    return opened.st_size == 0 and (current.st_dev, current.st_ino) == (
        opened.st_dev,
        opened.st_ino,
    )


@dataclass
class HeldLock:
    """One held kernel lock that only removes scaffolding it created itself."""

    path: Path
    descriptor: int
    created: bool
    remove_on_release: bool = True

    def __enter__(self) -> HeldLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def release(self) -> None:
        if sys.platform == "win32":  # pragma: no cover - Windows only
            self._release_windows()
            return
        with contextlib.suppress(OSError):
            if (
                self.remove_on_release
                and self.created
                and _can_unlink_own_scaffolding(self.path, os.fstat(self.descriptor))
            ):
                os.unlink(self.path)
            _unlock_fd(self.descriptor)
        os.close(self.descriptor)

    def _release_windows(self) -> None:  # pragma: no cover - Windows only
        opened: os.stat_result | None = None
        should_unlink = False
        with contextlib.suppress(OSError):
            if self.remove_on_release and self.created:
                opened = os.fstat(self.descriptor)
                should_unlink = _can_unlink_own_scaffolding(self.path, opened)
            _unlock_fd(self.descriptor)
        os.close(self.descriptor)
        if should_unlink and opened is not None:
            with contextlib.suppress(OSError):
                if _can_unlink_own_scaffolding(self.path, opened):
                    os.unlink(self.path)


def _open_flags(path: Path) -> int:
    if sys.platform == "win32":  # pragma: no cover - Windows only
        if path.is_symlink():
            raise LockUnavailable
        return os.O_RDWR | getattr(os, "O_BINARY", 0)
    return os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _open_exclusive_or_existing(path: Path, flags: int, *, create: bool) -> tuple[int, bool]:
    if create and not (path.exists() or path.is_symlink()):
        try:
            return os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600), True
        except FileExistsError:
            pass
        except OSError as error:
            raise LockUnavailable from error
    try:
        return os.open(path, flags), False
    except OSError as error:
        if _is_busy_error(error):
            raise LockBusy from error
        raise LockUnavailable from error


def _open(path: Path, *, create: bool) -> tuple[int, bool]:
    flags = _open_flags(path)
    descriptor, created = _open_exclusive_or_existing(path, flags, create=create)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise LockUnavailable
    except OSError as error:
        os.close(descriptor)
        raise LockUnavailable from error
    except LockUnavailable:
        os.close(descriptor)
        if created:
            with contextlib.suppress(OSError):
                os.unlink(path)
        raise
    return descriptor, created


def hold_lock(path: str | Path, *, create: bool) -> HeldLock:
    """Acquire one non-blocking exclusive lock, or raise without waiting."""
    target = Path(path)
    descriptor, created = _open(target, create=create)
    try:
        _lock_fd(descriptor)
    except OSError as error:
        # Never unlink here: a process that opened the file between our create
        # and lock could already own it, and removing the path would split the
        # lock across two inodes.
        os.close(descriptor)
        if _is_busy_error(error):
            raise LockBusy from error
        raise LockUnavailable from error
    held = HeldLock(target, descriptor, created=created)
    _require_same_file(held)
    return held


def _require_same_file(held: HeldLock) -> None:
    try:
        current = held.path.stat(follow_symlinks=False)
        opened = os.fstat(held.descriptor)
    except OSError as error:
        held.release()
        raise LockUnavailable from error
    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
        held.release()
        raise LockUnavailable


def acquire_persistent_lock(path: str | Path, timeout: float = -1) -> HeldLock:
    """Wait for an exclusive lock whose file must survive release, even on POSIX."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            held = hold_lock(path, create=True)
        except LockBusy:
            remaining = deadline - time.monotonic()
            if timeout >= 0 and remaining <= 0:
                raise
            time.sleep(0.05 if timeout < 0 else min(0.05, remaining))
        else:
            # This inode is durable scaffolding, not a temporary probe file.
            held.remove_on_release = False
            return held


__all__ = [
    "acquire_persistent_lock",
    "HeldLock",
    "LockBusy",
    "LockUnavailable",
    "hold_lock",
]
