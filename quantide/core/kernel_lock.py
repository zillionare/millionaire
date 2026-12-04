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
from dataclasses import dataclass
from pathlib import Path

_LOCK_BUSY = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}


class LockBusy(Exception):
    """Another process holds the kernel lock."""


class LockUnavailable(Exception):
    """The path cannot be opened, locked or verified as a regular file."""


@dataclass
class HeldLock:
    """One held kernel lock that only removes scaffolding it created itself."""

    path: Path
    descriptor: int
    created: bool

    def release(self) -> None:
        import fcntl

        with contextlib.suppress(OSError):
            if self.created:
                opened = os.fstat(self.descriptor)
                current = self.path.stat(follow_symlinks=False)
                if opened.st_size == 0 and (current.st_dev, current.st_ino) == (
                    opened.st_dev,
                    opened.st_ino,
                ):
                    os.unlink(self.path)
            fcntl.flock(self.descriptor, fcntl.LOCK_UN)
        os.close(self.descriptor)


def _open(path: Path, *, create: bool) -> tuple[int, bool]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = -1
    created = False
    if create and not (path.exists() or path.is_symlink()):
        try:
            descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            pass
        except OSError as error:
            raise LockUnavailable from error
    if descriptor < 0:
        try:
            descriptor = os.open(path, flags)
        except OSError as error:
            raise LockUnavailable from error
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
    import fcntl

    target = Path(path)
    descriptor, created = _open(target, create=create)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        # Never unlink here: a process that opened the file between our create
        # and flock could already own it, and removing the path would split the
        # lock across two inodes.
        os.close(descriptor)
        if error.errno in _LOCK_BUSY:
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


__all__ = [
    "HeldLock",
    "LockBusy",
    "LockUnavailable",
    "hold_lock",
]
