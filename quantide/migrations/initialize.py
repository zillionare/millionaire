"""Explicit initialization of a brand-new v1 profile.

This module wires the already-verified primitives together:

- :func:`quantide.migrations.baseline.create_v1_database`
- :func:`quantide.migrations.manifests.create_config_manifest`
- :func:`quantide.migrations.manifests.create_data_manifest`
- :func:`quantide.migrations.profile.inspect_production_profile`

The profile layout is read from real paths: the SQLite database and
``config_manifest.json`` live in the config home, while ``data_manifest.json``
lives in the data home. Passing no data home keeps the original same-directory
shape.

Both roots must be explicit, existing directories outside the source checkout.
They are resolved and rejected when they alias the checkout, are non-directories
or nest inside one another; an identical pair means the same-directory profile.
Both roots must be provably empty (apart from this module's own initialization
lock files) before anything is written. An already complete, strictly
``CURRENT`` v1 profile is returned read-only and byte-stable. Anything else — an
older database, a partial profile, unknown content or a newer version — is
refused instead of adopted, repaired or retried.

One random, non-sensitive ``profile_id`` is generated per first-time creation
and written into both manifests, so a config home can never be idempotently
paired with another profile's data home. The identifier is not bound to paths,
app version or time, so a matched file set stays inspectable after a move.

The files are published by their own primitives, so this module does not
pretend the three writes are one atomic transaction, and config/data may live on
different filesystems. A failed step leaves the files that were already
published in place, reports the stage, and never deletes or rewrites files it
did not create. Such a half-built profile is not ``CURRENT`` and must not be
started.

First-time creation is serialized by one empty lock file per root, acquired in a
stable resolved-path order so two profiles with crossed roots cannot deadlock.
After the locks are held the whole profile is re-inspected, so a second process
either returns the completed profile idempotently or fails closed on a partial
one; it can never publish over or adopt another config home's data manifest.

Production startup, CLI, health, installer, backup and frozen fixtures are not
wired here. v0.5 and older profiles are never upgraded or adopted.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.core.kernel_lock import HeldLock, LockBusy, LockUnavailable, acquire_persistent_lock
from quantide.data.schema_guard import StorageInspection, StorageState
from quantide.migrations.baseline import BaselineError, create_v1_database
from quantide.migrations.errors import StorageGateError
from quantide.migrations.manifests import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    ManifestError,
    create_config_manifest,
    create_data_manifest,
    is_service_log_scaffolding,
    new_profile_id,
)
from quantide.migrations.profile import inspect_production_profile

DATABASE_FILE_NAME = "quantide.db"

#: The single lock used for first-time creation in one profile root. The file is
#: empty and ``.lock``-suffixed so the manifest freshness check already
#: recognises it as controlled scaffolding rather than user data.
PROFILE_LOCK_NAME = "quantide.initialize.lock"

#: The single-instance lock the service acquires before its first write. It is
#: created by ``quantide.core.instance_guard`` as empty scaffolding, so a
#: provably new config home may contain it before the profile exists.
INSTANCE_LOCK_NAME = ".quantide.pid.lock"

#: Web/bootstrap scaffolding that can exist before the first profile is
#: created. FastHTML page modules create the session key at import time, and a
#: service that was killed after publishing its diagnostic PID can leave that
#: file behind. A provably new config home may therefore already contain these
#: exact app-owned names; they are not user profile facts and never carry old
#: database content.
BOOTSTRAP_FILE_NAMES = frozenset({".session-key", ".session-key.lock", ".quantide.pid"})


class ProfileInitError(StorageGateError):
    """A brand-new v1 profile was refused or could not be completed."""


@dataclass(frozen=True)
class InitializedProfile:
    """Outcome of one explicit v1 profile initialization call."""

    directory: Path
    data_home: Path
    db_path: Path
    config_manifest_path: Path
    data_manifest_path: Path
    inspection: StorageInspection
    created: bool


@dataclass(frozen=True)
class _ProfileRoots:
    config_home: Path
    data_home: Path
    same_directory: bool


def _resolve_directory(directory: str | Path, *, label: str) -> Path:
    try:
        root = external_runtime_path(directory)
    except ValueError as error:
        raise ProfileInitError(
            StorageState.UNKNOWN,
            f"{label}必须位于源码树之外，拒绝写入",
            stage="path",
        ) from error
    if not root.exists():
        raise ProfileInitError(
            StorageState.MISSING,
            f"{label}不存在，不自动创建",
            stage="path",
        )
    if not root.is_dir():
        raise ProfileInitError(
            StorageState.UNKNOWN,
            f"{label}不是目录，拒绝写入",
            stage="path",
        )
    return root


def _resolve_roots(directory: str | Path, data_home: str | Path | None) -> _ProfileRoots:
    config_root = _resolve_directory(directory, label="config home ")
    data_root = (
        config_root if data_home is None else _resolve_directory(data_home, label="data home ")
    )
    try:
        resolved_config = config_root.resolve()
        resolved_data = data_root.resolve()
    except OSError as error:
        raise ProfileInitError(
            StorageState.UNKNOWN, "无法解析 profile 目录", stage="path"
        ) from error
    if resolved_config == resolved_data:
        return _ProfileRoots(config_root, config_root, True)
    if resolved_config.is_relative_to(resolved_data) or resolved_data.is_relative_to(
        resolved_config
    ):
        raise ProfileInitError(
            StorageState.UNKNOWN,
            "config home 与 data home 不能相互嵌套；请使用两个互不包含的目录，"
            "相同目录表示同目录 profile",
            stage="path",
        )
    return _ProfileRoots(config_root, data_root, False)


def _paths(
    roots: _ProfileRoots,
) -> tuple[Path, Path, Path]:
    return (
        roots.config_home / DATABASE_FILE_NAME,
        roots.config_home / CONFIG_MANIFEST_NAME,
        roots.data_home / DATA_MANIFEST_NAME,
    )


def _inspect(roots: _ProfileRoots) -> StorageInspection:
    db_path, config_path, data_path = _paths(roots)
    return inspect_production_profile(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        config_dir=roots.config_home,
        data_home=roots.data_home,
    )


def _result(
    roots: _ProfileRoots,
    inspection: StorageInspection,
    *,
    created: bool,
) -> InitializedProfile:
    db_path, config_path, data_path = _paths(roots)
    return InitializedProfile(
        directory=roots.config_home,
        data_home=roots.data_home,
        db_path=db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        inspection=inspection,
        created=created,
    )


def _reject_existing_profile(
    inspection: StorageInspection,
    db_path: Path,
    config_path: Path,
    data_path: Path,
) -> None:
    if not any(path.exists() or path.is_symlink() for path in (db_path, config_path, data_path)):
        return
    detail = inspection.detail or "既有 profile 不是完整 CURRENT v1"
    raise ProfileInitError(
        inspection.state,
        f"目标已有 profile 文件但不是完整 CURRENT v1，拒绝自动修复：{detail}",
        stage="precheck",
        inspection=inspection,
    )


def _is_own_lock_file(entry: Path) -> bool:
    """Only the exact empty, app-owned lock files are scaffolding.

    ``quantide.initialize.lock`` is this module's own initialization lock;
    ``.quantide.pid.lock`` is the instance lock the service holds across
    startup. Any other name, a non-empty file, a link or a special file is not
    scaffolding.
    """
    if entry.name not in {PROFILE_LOCK_NAME, INSTANCE_LOCK_NAME}:
        return False
    if entry.is_symlink() or not entry.is_file():
        return False
    try:
        return entry.stat().st_size == 0
    except OSError:
        return False


def _is_bootstrap_scaffolding(entry: Path) -> bool:
    """Known app-owned files or service log dir that may exist before profile creation."""
    if is_service_log_scaffolding(entry):
        return True
    if entry.name not in BOOTSTRAP_FILE_NAMES:
        return False
    if entry.is_symlink() or not entry.is_file():
        return False
    try:
        return entry.stat().st_size >= 0
    except OSError:
        return False


def _reject_unknown_entries(root: Path, *, label: str) -> None:
    try:
        entries = tuple(root.iterdir())
    except OSError as error:
        raise ProfileInitError(
            StorageState.UNKNOWN,
            f"{label}无法读取，拒绝写入",
            stage="freshness",
        ) from error
    unexpected = [
        entry
        for entry in entries
        if not _is_own_lock_file(entry) and not _is_bootstrap_scaffolding(entry)
    ]
    if unexpected:
        raise ProfileInitError(
            StorageState.UNKNOWN,
            f"{label}已有未知内容，不能当作全新 profile",
            stage="freshness",
        )


def fresh_directory_refusal(root: str | Path) -> str | None:
    """Read-only freshness check that matches first-time initialization.

    A directory that does not exist, or that contains only this module's empty
    initialization lock and approved app bootstrap files, may be treated as
    fresh. Any other existing entry is unknown user content and is refused
    without echoing names. This function never creates or repairs anything.
    """
    path = Path(root)
    if not path.exists() and not path.is_symlink():
        return None
    if not path.is_dir():
        return "profile 路径不是目录，拒绝按全新环境启动"
    try:
        entries = tuple(path.iterdir())
    except OSError:
        return "profile 目录无法读取，拒绝按全新环境启动"
    if any(
        not _is_own_lock_file(entry) and not _is_bootstrap_scaffolding(entry) for entry in entries
    ):
        return "profile 目录已有未知内容，不能当作全新环境启动"
    return None


def _reject_unsafe_roots(roots: _ProfileRoots) -> None:
    _reject_unknown_entries(roots.config_home, label="config home ")
    if not roots.same_directory:
        _reject_unknown_entries(roots.data_home, label="data home ")


def _create_database(path: Path, app_version: str | None) -> None:
    try:
        create_v1_database(path, app_version=app_version)
    except BaselineError as error:
        raise ProfileInitError(error.state, error.detail, stage="database") from error


def _create_config_manifest(path: Path, app_version: str | None, profile_id: str) -> None:
    try:
        create_config_manifest(path, app_version=app_version, profile_id=profile_id)
    except ManifestError as error:
        raise ProfileInitError(error.state, error.detail, stage="config_manifest") from error


def _create_data_manifest(path: Path, app_version: str | None, profile_id: str) -> None:
    try:
        create_data_manifest(path, app_version=app_version, profile_id=profile_id)
    except ManifestError as error:
        raise ProfileInitError(error.state, error.detail, stage="data_manifest") from error


def _lock_targets(roots: _ProfileRoots) -> tuple[Path, ...]:
    targets = [roots.config_home / PROFILE_LOCK_NAME]
    if not roots.same_directory:
        targets.append(roots.data_home / PROFILE_LOCK_NAME)
    # Normalize before ordering so two processes that describe the same roots
    # with different textual paths still acquire the locks in one order.
    return tuple(sorted(targets, key=lambda path: str(path.resolve())))


def _acquire_lock(lock_path: Path, timeout: float) -> HeldLock:
    try:
        return acquire_persistent_lock(lock_path, timeout)
    except LockBusy as error:
        raise ProfileInitError(
            StorageState.UNKNOWN,
            "另一个进程正在初始化该 profile，锁等待超时",
            stage="lock",
        ) from error
    except (LockUnavailable, OSError) as error:
        raise ProfileInitError(
            StorageState.UNKNOWN,
            "无法获取 profile 初始化锁，拒绝写入",
            stage="lock",
        ) from error


def _acquire_locks(roots: _ProfileRoots, timeout: float) -> tuple[HeldLock, ...]:
    locks: list[HeldLock] = []
    try:
        for target in _lock_targets(roots):
            locks.append(_acquire_lock(target, timeout))
    except BaseException:
        for lock in reversed(locks):
            lock.release()
        raise
    return tuple(locks)


def _release_locks(locks: tuple[HeldLock, ...]) -> None:
    for lock in reversed(locks):
        lock.release()


def initialize_v1_profile(
    directory: str | Path,
    *,
    data_home: str | Path | None = None,
    app_version: str | None = None,
    lock_timeout: float = 30.0,
) -> InitializedProfile:
    """Create a brand-new v1 profile using real config and data roots.

    ``directory`` is the config home: it holds ``quantide.db`` and
    ``config_manifest.json``. ``data_home`` holds ``data_manifest.json``; when
    omitted it is the same directory, preserving the original same-directory
    call shape. The two roots must be distinct and non-nested when separate.

    A complete, strictly ``CURRENT`` v1 profile is returned read-only with
    ``created=False`` and all three files untouched. A fresh pair of roots is
    initialized under one persistent kernel lock per root, acquired in a
    stable order, and re-checked after the locks are held. First-time creation
    writes one random ``profile_id`` into both manifests so cross-paired config
    and data directories are refused instead of treated as idempotent.

    Any existing non-``CURRENT`` profile, unknown directory content, source
    checkout path, newer version or partial output is refused with a staged
    :class:`ProfileInitError`. Partial output from a failed step is left in
    place for diagnosis and is never deleted, repaired or retried automatically.

    The empty lock files stay behind as known scaffolding. A concurrent caller
    that observes a mid-initialization staging file or partial profile fails
    closed with ``stage`` of ``freshness`` or ``precheck``; retry once the other
    initializer has finished to get the byte-stable ``CURRENT`` idempotent
    result. It never reports a second creation.
    """
    roots = _resolve_roots(directory, data_home)
    db_path, config_path, data_path = _paths(roots)

    inspection = _inspect(roots)
    if inspection.state is StorageState.CURRENT:
        return _result(roots, inspection, created=False)
    # Refuse obviously unsafe roots before creating even a lock file.
    _reject_existing_profile(inspection, db_path, config_path, data_path)
    _reject_unsafe_roots(roots)

    locks = _acquire_locks(roots, lock_timeout)
    try:
        inspection = _inspect(roots)
        if inspection.state is StorageState.CURRENT:
            return _result(roots, inspection, created=False)
        _reject_existing_profile(inspection, db_path, config_path, data_path)
        _reject_unsafe_roots(roots)

        _create_database(db_path, app_version)
        profile_id = new_profile_id()
        _create_config_manifest(config_path, app_version, profile_id)
        _create_data_manifest(data_path, app_version, profile_id)

        inspection = _inspect(roots)
        if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
            detail = inspection.detail or "初始化结果不是完整 CURRENT v1"
            raise ProfileInitError(
                inspection.state,
                f"初始化后复核未通过，已发布的文件保留待诊断：{detail}",
                stage="verify",
                inspection=inspection,
            )
        return _result(roots, inspection, created=True)
    finally:
        _release_locks(locks)


__all__ = [
    "DATABASE_FILE_NAME",
    "INSTANCE_LOCK_NAME",
    "PROFILE_LOCK_NAME",
    "InitializedProfile",
    "ProfileInitError",
    "initialize_v1_profile",
]
