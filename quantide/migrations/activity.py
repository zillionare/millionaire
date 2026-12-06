"""Read-only "is this profile stopped?" precondition for write commands.

A cold backup may only run against a profile no other process is actively using.
A missing WAL sidecar is *not* proof of that: a running service or a concurrent
initializer/migrator can keep the database open without leaving one. This module
reuses the project's real cross-process lock contract instead of guessing from a
PID, a port or a file's absence:

- the running app holds ``<config>/.quantide.pid.lock`` for its whole lifetime
  (``quantide.core.instance_guard.acquire_instance_guard``);
- first-time initialization holds ``quantide.initialize.lock`` in each root it
  may write (``quantide.migrations.initialize``);
- a future ``migrate apply`` must hold ``quantide.migrate.lock`` in the config
  root (the canonical name this module probes).

The probe opens an existing lock file read-only and attempts one non-blocking
exclusive ``flock``. A held lock is reported as active; a free lock is released
immediately. The probe never waits, never steals a held lock and never truncates
or rewrites one. When a lock path exists but cannot be inspected safely (symlink,
non-regular file, permission or an unsupported platform primitive) the state is
``UNKNOWN`` rather than ``STOPPED``.

:func:`exclusive_profile` additionally *holds* the real kernel locks for the
duration of one write. On POSIX it holds a read-only descriptor, so it never
truncates, rewrites or unlinks what it locks. The instance lock
(``.quantide.pid.lock``) is the same lock the running app's
``acquire_instance_guard`` owns, so holding it prevents any service from
acquiring the instance guard during the backup, even when the path did not exist
before the backup. The initialization lock is the first probe of the app's
startup guard, so holding it also makes a service that starts during the
operation refuse to open the database. Missing lock files are created only for
these two exact, app-owned names, as empty regular-file scaffolding, and are
removed again before returning only when this call created them and the path
still names that same inode. The source bytes are left unchanged. A concurrent
start that already passed both guards before the hold is caught by the bundle
writer's before/after source-plan equality check.

On Windows there is no primitive in this slice that both probes without writing
and preserves a foreign lock file, so an existing lock path is ``UNKNOWN`` and
backup creation refuses rather than claiming that a profile is stopped.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from quantide.core.kernel_lock import HeldLock, LockBusy, LockUnavailable, hold_lock
from quantide.data.schema_guard import StorageState
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import INSTANCE_LOCK_NAME, PROFILE_LOCK_NAME

#: Canonical migration lock a future ``migrate apply`` must hold. Nothing writes
#: it yet, so its absence is the normal state; the name is fixed here so the
#: stop precondition and the applier cannot silently diverge.
MIGRATION_LOCK_NAME = "quantide.migrate.lock"

_LOCK_BUSY = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}


class ActivityState(StrEnum):
    """Whether the profile is provably stopped for an exclusive operation."""

    STOPPED = "STOPPED"
    RUNNING = "RUNNING"
    INITIALIZING = "INITIALIZING"
    MIGRATING = "MIGRATING"
    UNKNOWN = "UNKNOWN"


class ProfileActivityError(StorageGateError):
    """A profile could not be proven stopped for an exclusive write."""

    def __init__(self, state: StorageState, detail: str, *, stage: str = "activity"):
        super().__init__(state, detail, stage=stage)


@dataclass(frozen=True)
class ProfileActivity:
    """Outcome of the read-only stop check for one profile."""

    state: ActivityState
    detail: str
    held: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()

    @property
    def stopped(self) -> bool:
        return self.state is ActivityState.STOPPED


def _probe_flock(path: Path) -> bool | None:
    """Return ``True`` if held, ``False`` if free, ``None`` if undeterminable."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - POSIX only
        return None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except OSError:
        return None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in _LOCK_BUSY:
                return True
            return None
        else:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return False
    finally:
        os.close(descriptor)


def _probe_windows_lock(path: Path) -> bool | None:  # pragma: no cover - Windows only
    """Non-destructive byte-0 lock probe using msvcrt.locking (no O_CREAT/O_TRUNC)."""
    if sys.platform != "win32":
        return None
    import msvcrt

    busy_errors = {32, 33}
    try:
        descriptor = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    except OSError as error:
        if error.errno in _LOCK_BUSY or getattr(error, "winerror", None) in busy_errors:
            return True
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if (
                error.errno in _LOCK_BUSY
                or error.errno == errno.EDEADLK
                or getattr(error, "winerror", None) in busy_errors
            ):
                return True
            return None
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return False
    except OSError:
        return None
    finally:
        os.close(descriptor)


def probe_lock(path: Path) -> bool | None:
    """Read-only probe of one existing lock file.

    Returns ``False`` when the path does not exist (nothing holds it), ``True``
    when another process holds the kernel lock, and ``None`` when the path
    exists but cannot be safely classified. Never creates, truncates, rewrites
    or unlinks the file.
    """
    try:
        if not path.exists() and not path.is_symlink():
            return False
        if path.is_symlink() or not path.is_file():
            return None
    except OSError:
        return None
    if sys.platform == "win32":  # pragma: no cover - Windows only
        return _probe_windows_lock(path)
    return _probe_flock(path)


def _lock_targets(config_home: Path, data_home: Path) -> tuple[tuple[str, Path], ...]:
    targets: list[tuple[str, Path]] = [
        ("service", config_home / INSTANCE_LOCK_NAME),
        ("initialization", config_home / PROFILE_LOCK_NAME),
        ("migration", config_home / MIGRATION_LOCK_NAME),
    ]
    if data_home != config_home:
        targets.append(("initialization_data", data_home / PROFILE_LOCK_NAME))
    return tuple(targets)


def inspect_profile_activity(config_home: str | Path, data_home: str | Path) -> ProfileActivity:
    """Classify whether the profile is stopped, without creating anything."""
    config = Path(config_home)
    data = Path(data_home)
    held: list[str] = []
    unknown: list[str] = []
    for role, path in _lock_targets(config, data):
        result = probe_lock(path)
        if result is True:
            held.append(role)
        elif result is None:
            unknown.append(role)
    if "service" in held:
        return ProfileActivity(
            ActivityState.RUNNING,
            "检测到运行中的服务持有实例锁，拒绝在活动 profile 上创建备份",
            tuple(held),
            tuple(unknown),
        )
    if "initialization" in held or "initialization_data" in held:
        return ProfileActivity(
            ActivityState.INITIALIZING,
            "另一个进程正在初始化该 profile，拒绝并发备份",
            tuple(held),
            tuple(unknown),
        )
    if "migration" in held:
        return ProfileActivity(
            ActivityState.MIGRATING,
            "另一个进程正在迁移该 profile，拒绝并发备份",
            tuple(held),
            tuple(unknown),
        )
    if unknown:
        return ProfileActivity(
            ActivityState.UNKNOWN,
            "无法判定该 profile 是否已停止，拒绝创建备份",
            tuple(held),
            tuple(unknown),
        )
    return ProfileActivity(
        ActivityState.STOPPED,
        "未检测到运行中服务或初始化/迁移锁",
    )


class _HeldLocks:
    """All POSIX kernel locks one exclusive operation holds."""

    def __init__(self) -> None:
        self._held: list[HeldLock] = []
        self.roles: set[str] = set()

    def hold(self, role: str, path: Path, *, create: bool, detail: str) -> None:
        try:
            self._held.append(hold_lock(path, create=create))
        except LockBusy as error:
            raise ProfileActivityError(StorageState.LOCKED, detail) from error
        except LockUnavailable as error:
            raise ProfileActivityError(StorageState.UNKNOWN, detail) from error
        self.roles.add(role)

    def release(self) -> None:
        for item in reversed(self._held):
            item.release()
        self._held.clear()
        self.roles.clear()


def _lock_detail(role: str) -> str:
    if role.startswith("initialization"):
        return "另一个进程正在初始化该 profile，拒绝并发备份"
    if role == "service":
        return "检测到运行中的服务持有实例锁，拒绝在活动 profile 上创建备份"
    return "另一个进程正在迁移该 profile，拒绝并发备份"


def _hold_targets(held: _HeldLocks, targets: list[tuple[str, Path]]) -> None:
    for role, path in targets:
        detail = _lock_detail(role)
        if role.startswith("initialization") or role == "service":
            # These two names are exact, app-owned locks. The instance lock is
            # the same kernel lock ``acquire_instance_guard`` owns, so it must
            # be held even when the path is initially absent: otherwise a
            # service that already passed the read-only startup guard could
            # acquire the instance guard while the backup is running.
            held.hold(role, path, create=True, detail=detail)
            continue
        if not (path.exists() or path.is_symlink()):
            # Migration lock absence is the normal state and creating it would
            # make the excluded path appear unnecessarily. The future applier
            # must refuse if it cannot acquire this same name.
            continue
        held.hold(role, path, create=False, detail=detail)


def _require_no_late_migration(held: _HeldLocks, config: Path) -> None:
    """Refuse a migration lock that appeared after the first probe."""
    if "migration" in held.roles:
        return
    if probe_lock(config / MIGRATION_LOCK_NAME) is not False:
        raise ProfileActivityError(
            StorageState.LOCKED,
            "备份期间检测到迁移锁，另一个进程可能刚开始迁移",
        )


@contextmanager
def exclusive_profile(config_home: str | Path, data_home: str | Path) -> Iterator[ProfileActivity]:
    """Prove the profile stopped, then hold its locks for one write.

    On entry the read-only activity probe refuses a running service, a
    concurrent initializer/migrator and any undeterminable lock path. Then the
    real kernel locks are acquired without waiting: the initialization locks,
    the instance lock (the exact same name ``acquire_instance_guard`` uses) and
    an existing migration lock. The instance lock is created as empty
    app-owned scaffolding when absent, so a service that already passed the
    read-only startup guard still cannot acquire the instance guard during the
    backup. Only the two exact app-owned names are created, only as verified
    regular files; an existing foreign file is held read-only and never
    rewritten. Created scaffolding is removed again only when the path still
    names the same inode and remains empty. The bundle writer's before/after
    source-plan equality check catches a start that already wrote before both
    holds were taken.
    """
    config = Path(config_home)
    data = Path(data_home)
    activity = inspect_profile_activity(config, data)
    if activity.state is not ActivityState.STOPPED:
        state = (
            StorageState.UNKNOWN if activity.state is ActivityState.UNKNOWN else StorageState.LOCKED
        )
        raise ProfileActivityError(state, activity.detail, stage="activity")

    initialization = sorted(
        (
            (role, path)
            for role, path in _lock_targets(config, data)
            if role.startswith("initialization")
        ),
        key=lambda item: str(item[1].resolve()),
    )
    others = sorted(
        (
            (role, path)
            for role, path in _lock_targets(config, data)
            if not role.startswith("initialization")
        ),
        key=lambda item: str(item[1].resolve()),
    )
    held = _HeldLocks()
    try:
        _hold_targets(held, initialization)
        _hold_targets(held, others)
        _require_no_late_migration(held, config)
        yield ProfileActivity(
            ActivityState.STOPPED,
            "已确认 profile 停止并持有实例锁与初始化锁",
            tuple(role for role, _path in initialization) + ("service",),
        )
    finally:
        held.release()


__all__ = [
    "ActivityState",
    "INSTANCE_LOCK_NAME",
    "MIGRATION_LOCK_NAME",
    "ProfileActivity",
    "ProfileActivityError",
    "exclusive_profile",
    "inspect_profile_activity",
    "probe_lock",
]
