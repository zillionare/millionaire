"""Cold SQLite snapshot kernel for an explicitly stopped, verified v1 database.

This slice is intentionally narrow. It copies one SQLite file with
``sqlite3.Connection.backup`` from a read-only source into a new, externally
located target file. It does not support online/WAL databases, include
config/data/user files, run migrations, restore, or claim that the result is a
complete restorable backup. Those arrive in later packages. The companion
``quantide.migrations.backup_manifest`` module can record and verify metadata
for one published snapshot, but it too is not a complete backup.

A source is accepted only when it is a regular file outside the source checkout,
has no ``-wal``, ``-shm`` or ``-journal`` sidecar (not even an empty one), and
passes the production v1 checksum plus frozen-schema verification. The snapshot
is verified again before an atomic, non-overwriting hard-link publish. Any
failure removes only this call's staging file; an existing target or any other
file is never modified.

Passwords, account facts and database values stay inside the SQLite snapshot;
they are never read into manifest or log output by this module.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import (
    SchemaInspection,
    StorageState,
    open_read_only_database,
)
from quantide.migrations.baseline import BASELINE_VERSION
from quantide.migrations.errors import StorageGateError
from quantide.migrations.profile import inspect_connection_strict

_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_HASH_CHUNK = 1024 * 1024


class SnapshotError(StorageGateError):
    """A stopped-database snapshot was refused or failed at a named stage."""


@dataclass(frozen=True)
class DatabaseSnapshot:
    """A verified cold copy of one SQLite database file."""

    path: Path
    bytes: int
    sha256: str
    db_schema: int
    tables: tuple[str, ...]


@dataclass(frozen=True)
class _SnapshotIdentity:
    """Private identity of the staging file this call published.

    Recorded from the temporary regular file created for the snapshot, at the
    exclusive hard-link publish, so a later ``stat`` of the target path cannot
    substitute a foreign inode.
    """

    device: int
    inode: int


def snapshot_stopped_database(source: str | Path, destination: str | Path) -> DatabaseSnapshot:
    """Copy a stopped, verified v1 database into a new external target file.

    ``destination`` must not exist and its parent must already be a directory.
    The returned path is the resolved final target.
    """
    snapshot, _identity = _snapshot_stopped_database_with_identity(source, destination)
    return snapshot


def _snapshot_stopped_database_with_identity(
    source: str | Path, destination: str | Path
) -> tuple[DatabaseSnapshot, _SnapshotIdentity]:
    """Snapshot a stopped database and return the private publish identity."""
    source_path = _external_path(source, "来源数据库", "path")
    target = _external_path(destination, "快照目标", "path")
    _require_stopped_source(source_path)
    if os.path.lexists(target):
        raise SnapshotError(StorageState.UNKNOWN, "快照目标已存在，拒绝覆盖", stage="target")
    if _same_path(source_path, target) or target in _sidecars(source_path):
        raise SnapshotError(
            StorageState.UNKNOWN, "快照目标不能与来源数据库或其 sidecar 同址", stage="target"
        )
    if not target.parent.is_dir():
        raise SnapshotError(StorageState.MISSING, "快照目标目录不存在，不自动创建", stage="path")

    source = source_path.resolve()
    target = target.resolve()
    fingerprint = _fingerprint(source)
    connection = _open_source(source)
    staging: Path | None = None
    try:
        source_inspection = inspect_connection_strict(connection)
        _require_current_source(source_inspection)
        source_tables = _user_tables(connection)
        staging = _create_staging(target)
        _copy_into_staging(connection, staging)
        if _fingerprint(source) != fingerprint or any(
            os.path.lexists(path) for path in _sidecars(source)
        ):
            raise SnapshotError(
                StorageState.UNKNOWN,
                "来源数据库在快照期间发生变化，拒绝完成",
                stage="source",
            )
        snapshot_inspection, snapshot_tables = _inspect_snapshot(staging)
        _require_matching_snapshot(
            source_inspection, snapshot_inspection, source_tables, snapshot_tables
        )
        size, digest = _hash_snapshot(staging)
        _fsync(staging)
        _secure_file(staging)
        identity = _publish(staging, target)
        return (
            DatabaseSnapshot(
                path=target,
                bytes=size,
                sha256=digest,
                db_schema=snapshot_inspection.migration_version or BASELINE_VERSION,
                tables=snapshot_tables,
            ),
            identity,
        )
    finally:
        connection.close()
        if staging is not None:
            _cleanup(staging)


def _external_path(value: str | Path, label: str, stage: str) -> Path:
    try:
        return external_runtime_path(value)
    except (OSError, ValueError):
        raise SnapshotError(
            StorageState.UNKNOWN, f"{label}必须位于源码树之外", stage=stage
        ) from None


def _same_path(first: Path, second: Path) -> bool:
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return False


def _sidecars(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_name(path.name + suffix) for suffix in _SIDECAR_SUFFIXES)


def _require_stopped_source(source: Path) -> None:
    if not os.path.lexists(source):
        raise SnapshotError(StorageState.MISSING, "来源数据库不存在", stage="source")
    if source.is_symlink() or not source.is_file():
        raise SnapshotError(
            StorageState.UNKNOWN, "来源数据库必须是已停止的普通文件", stage="source"
        )
    for sidecar in _sidecars(source):
        if os.path.lexists(sidecar):
            raise SnapshotError(
                StorageState.UNKNOWN,
                "来源数据库存在 WAL、共享内存或回滚日志 sidecar，拒绝冷库快照",
                stage="source",
            )
    if source.stat().st_size == 0:
        raise SnapshotError(
            StorageState.EMPTY, "来源数据库为空，不是已核验的 v1 数据库", stage="source"
        )


def _open_source(source: Path) -> sqlite3.Connection:
    try:
        return open_read_only_database(source)
    except sqlite3.Error:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法以只读方式打开来源数据库", stage="source"
        ) from None


def _require_current_source(inspection: SchemaInspection) -> None:
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise SnapshotError(
            inspection.state,
            "来源数据库未通过生产 v1 版本与结构校验",
            stage="source",
            inspection=inspection,
        )
    if (
        inspection.user_version != BASELINE_VERSION
        or inspection.migration_version != BASELINE_VERSION
    ):
        raise SnapshotError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "来源数据库版本不是当前生产 v1 基线",
            stage="source",
            inspection=inspection,
        )


def _fingerprint(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _user_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
        "ORDER BY name"
    ).fetchall()
    return tuple(str(row[0]) for row in rows)


def _create_staging(target: Path) -> Path:
    try:
        descriptor, name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
        )
    except OSError:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法在目标目录创建快照暂存文件", stage="snapshot"
        ) from None
    try:
        os.close(descriptor)
    except OSError:
        _cleanup(Path(name))
        raise SnapshotError(
            StorageState.UNKNOWN, "无法关闭快照暂存文件", stage="snapshot"
        ) from None
    return Path(name)


def _copy_into_staging(source: sqlite3.Connection, staging: Path) -> None:
    try:
        target = sqlite3.connect(staging)
    except sqlite3.Error:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法打开快照暂存数据库", stage="snapshot"
        ) from None
    try:
        _copy_snapshot(source, target)
        target.execute("PRAGMA journal_mode = DELETE")
    except sqlite3.Error as error:
        state = StorageState.LOCKED if _is_busy(error) else StorageState.UNKNOWN
        raise SnapshotError(state, "SQLite 冷库快照复制失败", stage="snapshot") from None
    finally:
        target.close()


def _copy_snapshot(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    source.backup(target, sleep=0)


def _is_busy(error: sqlite3.Error) -> bool:
    message = str(error).lower()
    return "locked" in message or "busy" in message


def _inspect_snapshot(staging: Path) -> tuple[SchemaInspection, tuple[str, ...]]:
    try:
        connection = open_read_only_database(staging)
    except sqlite3.Error:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法以只读方式打开快照", stage="verify"
        ) from None
    try:
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.Error:
            raise SnapshotError(
                StorageState.UNKNOWN, "快照完整性检查无法读取", stage="verify"
            ) from None
        if not integrity or integrity[0] != "ok":
            raise SnapshotError(StorageState.UNKNOWN, "快照完整性检查未通过", stage="verify")
        inspection = inspect_connection_strict(connection)
        tables = _user_tables(connection)
        return inspection, tables
    finally:
        connection.close()


def _require_matching_snapshot(
    source: SchemaInspection,
    snapshot: SchemaInspection,
    source_tables: tuple[str, ...],
    snapshot_tables: tuple[str, ...],
) -> None:
    if snapshot.state is not StorageState.CURRENT or not snapshot.checksums_verified:
        raise SnapshotError(
            snapshot.state, "快照未通过生产 v1 版本与结构校验", stage="verify", inspection=snapshot
        )
    if (
        snapshot.user_version != source.user_version
        or snapshot.migration_version != source.migration_version
    ):
        raise SnapshotError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "快照版本与来源数据库不一致",
            stage="verify",
            inspection=snapshot,
        )
    if snapshot_tables != source_tables:
        raise SnapshotError(StorageState.UNKNOWN, "快照表结构与来源数据库不一致", stage="verify")


def _hash_snapshot(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(_HASH_CHUNK):
                digest.update(chunk)
        return path.stat().st_size, digest.hexdigest()
    except OSError:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法读取快照以计算摘要", stage="verify"
        ) from None


def _fsync(path: Path) -> None:
    try:
        with path.open("r+b") as handle:
            os.fsync(handle.fileno())
    except OSError:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法同步快照到持久存储", stage="snapshot"
        ) from None


def _secure_file(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        raise SnapshotError(
            StorageState.UNKNOWN, "无法设置快照文件权限", stage="permissions"
        ) from None


def _publish(staging: Path, target: Path) -> _SnapshotIdentity:
    """Hard-link the staging file to ``target`` and return the staged identity.

    The ``(device, inode)`` come from ``os.lstat(staging)`` before the hard link,
    so they identify the regular file this call created. After ``os.link`` the
    target names the same inode; a later stat of ``target`` is never trusted.
    """
    try:
        info = os.lstat(staging)
        if not stat.S_ISREG(info.st_mode):
            raise SnapshotError(StorageState.UNKNOWN, "快照暂存文件不是普通文件", stage="publish")
        identity = _SnapshotIdentity(info.st_dev, info.st_ino)
        os.link(staging, target)
    except FileExistsError:
        raise SnapshotError(
            StorageState.UNKNOWN, "快照目标已存在，拒绝覆盖", stage="target"
        ) from None
    except SnapshotError:
        raise
    except OSError:
        raise SnapshotError(
            StorageState.UNKNOWN, "平台不支持原子且不覆盖的快照发布", stage="publish"
        ) from None
    return identity


def _cleanup(staging: Path) -> None:
    for suffix in ("",) + _SIDECAR_SUFFIXES:
        try:
            staging.with_name(staging.name + suffix).unlink(missing_ok=True)
        except OSError:
            pass


__all__ = ["DatabaseSnapshot", "SnapshotError", "snapshot_stopped_database"]
