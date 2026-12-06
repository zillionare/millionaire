"""Read-only inspection of SQLite versions and storage manifests.

The functions in this module never create directories, databases, manifests,
journals or migration locks. SQLite files are opened read-only and immutable so
that even WAL databases do not gain ``-wal``/``-shm`` sidecar files. A database
with unmerged WAL or rollback-journal content is reported as ``UNKNOWN``
instead of being read through a possibly stale snapshot.

This module provides the version-level building blocks and the
:func:`inspect_storage` probe. That probe only compares version markers; it is
not the production readiness decision. Use
:func:`quantide.migrations.profile.inspect_production_profile` for the single
full read-only profile check that also verifies the real v1 business schema and
the strict manifest contract.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from quantide.storage_versions import (
    CONFIG_VERSION,
    DATA_LAYOUT_VERSION,
    DB_SCHEMA_VERSION,
    MIN_SUPPORTED_DB_SCHEMA,
)

SCHEMA_MIGRATIONS_TABLE = "schema_migrations"
_MIGRATION_COLUMNS = frozenset({"version", "name", "checksum", "applied_at", "app_version"})


class StorageState(StrEnum):
    """Outcome of a read-only storage compatibility check."""

    CURRENT = "CURRENT"
    MIGRATION_REQUIRED = "MIGRATION_REQUIRED"
    DATABASE_NEWER = "DATABASE_NEWER"
    CONFIG_NEWER = "CONFIG_NEWER"
    DATA_LAYOUT_NEWER = "DATA_LAYOUT_NEWER"
    UNVERSIONED_LEGACY = "UNVERSIONED_LEGACY"
    CHECKSUM_MISMATCH = "CHECKSUM_MISMATCH"
    VERSION_TABLE_INCONSISTENT = "VERSION_TABLE_INCONSISTENT"
    EMPTY = "EMPTY"
    MISSING = "MISSING"
    UNKNOWN = "UNKNOWN"
    LOCKED = "LOCKED"


@dataclass(frozen=True)
class MigrationRecord:
    """One applied row from ``schema_migrations``."""

    version: int
    name: str
    checksum: str
    applied_at: str
    app_version: str


@dataclass(frozen=True)
class SchemaInspection:
    """Read-only result for a database file or connection."""

    state: StorageState
    user_version: int | None
    migration_version: int | None
    latest_migration: MigrationRecord | None
    detail: str
    checksums_verified: bool = False


@dataclass(frozen=True)
class ManifestInspection:
    """Read-only result for a config or data-layout manifest."""

    state: StorageState
    version: int | None
    detail: str


@dataclass(frozen=True)
class ManifestDocument:
    """One manifest file read once: parsed payload or a fail-closed problem."""

    payload: dict[str, object] | None
    problem: ManifestInspection | None


@dataclass(frozen=True)
class StorageInspection:
    """Combined database, config-manifest and data-manifest compatibility."""

    state: StorageState
    database: SchemaInspection
    config: ManifestInspection
    data: ManifestInspection
    detail: str

    @property
    def checksums_verified(self) -> bool:
        """Whether the database's applied migration history was verified."""
        return self.database.checksums_verified


def _empty_inspection(detail: str) -> SchemaInspection:
    return SchemaInspection(StorageState.EMPTY, None, None, None, detail)


def _missing_inspection(detail: str) -> SchemaInspection:
    return SchemaInspection(StorageState.MISSING, None, None, None, detail)


def _unknown_inspection(detail: str) -> SchemaInspection:
    return SchemaInspection(StorageState.UNKNOWN, None, None, None, detail)


def _read_only_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def _sidecar_has_content(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return True


def _is_sqlite_internal_object(name: str) -> bool:
    """Match SQLite's reserved ``sqlite_`` prefix without LIKE wildcards."""
    return name.lower().startswith("sqlite_")


def _user_objects(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger', 'index')"
    ).fetchall()
    return [str(row[0]) for row in rows if not _is_sqlite_internal_object(str(row[0]))]


def _migration_columns(connection: sqlite3.Connection) -> frozenset[str]:
    rows = connection.execute(f"PRAGMA table_info({SCHEMA_MIGRATIONS_TABLE})").fetchall()
    return frozenset(str(row[1]) for row in rows)


class _InvalidMigrationRow(Exception):
    """A migration row has an unexpected type or a missing required value."""

    def __init__(self, row_number: int) -> None:
        super().__init__(row_number)
        self.row_number = row_number


def _require_text(value: object, row_number: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _InvalidMigrationRow(row_number)
    return value


def _read_migrations(connection: sqlite3.Connection) -> tuple[MigrationRecord, ...]:
    rows = connection.execute(
        f"SELECT version, name, checksum, applied_at, app_version "
        f"FROM {SCHEMA_MIGRATIONS_TABLE} ORDER BY version"
    ).fetchall()
    records: list[MigrationRecord] = []
    for index, row in enumerate(rows, start=1):
        version = row[0]
        if type(version) is not int or version < 1:
            raise _InvalidMigrationRow(index)
        records.append(
            MigrationRecord(
                version=version,
                name=_require_text(row[1], index),
                checksum=_require_text(row[2], index),
                applied_at=_require_text(row[3], index),
                app_version=_require_text(row[4], index),
            )
        )
    return tuple(records)


def _check_checksums(
    migrations: tuple[MigrationRecord, ...],
    expected_checksums: Mapping[int, str],
) -> str | None:
    for migration in migrations:
        expected = expected_checksums.get(migration.version)
        if expected is None:
            return f"缺少 v{migration.version} 的预期迁移校验和"
        if migration.checksum != expected:
            return f"v{migration.version} 迁移校验和不一致"
    return None


def _inspect_without_migration_table(
    connection: sqlite3.Connection,
    user_version: int,
    *,
    supported_version: int,
) -> SchemaInspection:
    objects = _user_objects(connection)
    if user_version > supported_version:
        return SchemaInspection(
            StorageState.DATABASE_NEWER,
            user_version,
            None,
            None,
            "数据库 PRAGMA user_version 高于当前程序支持版本，拒绝降级或继续启动",
        )
    if not objects:
        if user_version != 0:
            return SchemaInspection(
                StorageState.UNKNOWN,
                user_version,
                None,
                None,
                "数据库没有任何用户对象但 PRAGMA user_version 非 0，无法安全判定存储版本",
            )
        return SchemaInspection(
            StorageState.EMPTY,
            user_version,
            None,
            None,
            "数据库没有任何用户对象，可作为全新初始化候选",
        )
    if user_version != 0:
        return SchemaInspection(
            StorageState.UNKNOWN,
            user_version,
            None,
            None,
            "数据库没有版本表但 PRAGMA user_version 非 0，无法安全判定存储版本",
        )
    return SchemaInspection(
        StorageState.UNVERSIONED_LEGACY,
        user_version,
        None,
        None,
        "数据库没有版本表，不支持从 v0.5 或更早版本升级；不提供 adopt，不写入、不删除任何数据",
    )


def _inspect_empty_migration_table(
    connection: sqlite3.Connection,
    user_version: int,
    *,
    supported_version: int,
) -> SchemaInspection:
    if user_version > supported_version:
        return SchemaInspection(
            StorageState.DATABASE_NEWER,
            user_version,
            None,
            None,
            "迁移表为空但 PRAGMA user_version 高于当前程序支持版本，拒绝降级或继续启动",
        )
    if user_version != 0:
        return SchemaInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            user_version,
            None,
            None,
            "迁移表为空但 PRAGMA user_version 非 0",
        )
    if set(_user_objects(connection)) == {SCHEMA_MIGRATIONS_TABLE}:
        return _empty_inspection("只有空的迁移表，可作为全新初始化候选")
    return _unknown_inspection("迁移表为空但存在其他数据对象，无法安全判定存储版本")


def _inspect_applied_migrations(
    migrations: tuple[MigrationRecord, ...],
    *,
    user_version: int,
    supported_version: int,
    expected_checksums: Mapping[int, str] | None,
) -> SchemaInspection:
    latest = migrations[-1]
    migration_version = latest.version
    for expected_version, migration in enumerate(migrations, start=MIN_SUPPORTED_DB_SCHEMA):
        if migration.version == expected_version:
            continue
        detail = (
            "迁移记录不是从 v1 基线开始"
            if expected_version == MIN_SUPPORTED_DB_SCHEMA
            else "迁移记录版本号不连续"
        )
        return SchemaInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            user_version,
            migration_version,
            latest,
            detail,
        )
    if user_version != migration_version:
        return SchemaInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            user_version,
            migration_version,
            latest,
            "schema_migrations 与 PRAGMA user_version 不一致",
        )
    if migration_version > supported_version:
        return SchemaInspection(
            StorageState.DATABASE_NEWER,
            user_version,
            migration_version,
            latest,
            "数据库来自更新版本，拒绝降级或继续启动",
        )
    checksums_verified = False
    if expected_checksums is not None:
        mismatch = _check_checksums(migrations, expected_checksums)
        if mismatch is not None:
            return SchemaInspection(
                StorageState.CHECKSUM_MISMATCH,
                user_version,
                migration_version,
                latest,
                mismatch,
            )
        checksums_verified = True
    if migration_version < supported_version:
        return SchemaInspection(
            StorageState.MIGRATION_REQUIRED,
            user_version,
            migration_version,
            latest,
            "数据库需要迁移后才能启动",
            checksums_verified=checksums_verified,
        )
    return SchemaInspection(
        StorageState.CURRENT,
        user_version,
        migration_version,
        latest,
        "" if checksums_verified else "未提供预期迁移校验和，已应用历史未校验",
        checksums_verified=checksums_verified,
    )


def _read_user_version(connection: sqlite3.Connection) -> int:
    value = connection.execute("PRAGMA user_version").fetchone()[0]
    if type(value) is not int or value < 0:
        raise sqlite3.DatabaseError("PRAGMA user_version 不是有效的非负整数")
    return value


def _inspect_open_connection(
    connection: sqlite3.Connection,
    *,
    expected_checksums: Mapping[int, str] | None,
    supported_version: int,
) -> SchemaInspection:
    user_version = _read_user_version(connection)
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (SCHEMA_MIGRATIONS_TABLE,),
    ).fetchone():
        return _inspect_without_migration_table(
            connection, user_version, supported_version=supported_version
        )

    columns = _migration_columns(connection)
    if not _MIGRATION_COLUMNS.issubset(columns):
        return SchemaInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            user_version,
            None,
            None,
            "schema_migrations 表结构不完整",
        )

    try:
        migrations = _read_migrations(connection)
    except _InvalidMigrationRow as error:
        return SchemaInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            user_version,
            None,
            None,
            f"schema_migrations 第 {error.row_number} 行类型或必填值不合法",
        )
    if not migrations:
        return _inspect_empty_migration_table(
            connection, user_version, supported_version=supported_version
        )
    return _inspect_applied_migrations(
        migrations,
        user_version=user_version,
        supported_version=supported_version,
        expected_checksums=expected_checksums,
    )


def inspect_connection(
    connection: sqlite3.Connection,
    *,
    expected_checksums: Mapping[int, str] | None = None,
    supported_version: int = DB_SCHEMA_VERSION,
) -> SchemaInspection:
    """Inspect an existing connection without writing to it."""
    try:
        return _inspect_open_connection(
            connection,
            expected_checksums=expected_checksums,
            supported_version=supported_version,
        )
    except sqlite3.DatabaseError as error:
        return _unknown_inspection(f"无法读取数据库：{error}")


def database_file_guard(path: str | Path) -> SchemaInspection | None:
    """Return a fail-closed inspection when a database file cannot be read.

    Returns ``None`` only when the file is a regular, non-empty SQLite file
    without unmerged sidecars, so callers may open it read-only exactly once.
    """
    db_path = Path(path)
    if not db_path.exists():
        return _missing_inspection("数据库文件不存在")
    if not db_path.is_file():
        return _unknown_inspection("数据库路径不是普通文件")
    for suffix in ("-wal", "-shm", "-journal"):
        if _sidecar_has_content(db_path.with_name(db_path.name + suffix)):
            return _unknown_inspection(
                "数据库存在未合并的 WAL、共享内存或回滚日志，拒绝读取可能过期的快照"
            )
    if db_path.stat().st_size == 0:
        return _empty_inspection("数据库文件为空，可作为全新初始化候选")
    return None


def open_read_only_database(path: str | Path) -> sqlite3.Connection:
    """Open an existing database immutably; the caller must close it."""
    return sqlite3.connect(_read_only_uri(Path(path)), uri=True)


def inspect_database_with_connection(
    path: str | Path,
    inspector: Callable[[sqlite3.Connection], SchemaInspection],
) -> SchemaInspection:
    """Guard, open once and delegate inspection of an existing database."""
    guard = database_file_guard(path)
    if guard is not None:
        return guard
    try:
        connection = open_read_only_database(path)
    except sqlite3.DatabaseError:
        return _unknown_inspection("无法以只读方式打开数据库")
    try:
        return inspector(connection)
    except sqlite3.DatabaseError:
        return _unknown_inspection("读取数据库时发生 SQLite 错误，拒绝继续判定")
    finally:
        connection.close()


def inspect_database(
    path: str | Path,
    *,
    expected_checksums: Mapping[int, str] | None = None,
    supported_version: int = DB_SCHEMA_VERSION,
) -> SchemaInspection:
    """Inspect a database file read-only without creating sidecar files."""

    def inspect(connection: sqlite3.Connection) -> SchemaInspection:
        return inspect_connection(
            connection,
            expected_checksums=expected_checksums,
            supported_version=supported_version,
        )

    return inspect_database_with_connection(path, inspect)


def inspect_manifest_payload(
    payload: object,
    *,
    version_key: str,
    supported_version: int,
    newer_state: StorageState,
) -> ManifestInspection:
    """Inspect an already-parsed manifest object without echoing its content."""
    if not isinstance(payload, dict):
        return ManifestInspection(StorageState.UNKNOWN, None, "manifest 顶层不是 JSON 对象")
    value = payload.get(version_key)
    if isinstance(value, bool) or not isinstance(value, int):
        return ManifestInspection(StorageState.UNKNOWN, None, f"manifest 缺少有效的 {version_key}")
    if value < 1:
        return ManifestInspection(StorageState.UNKNOWN, value, f"manifest 的 {version_key} 不合法")
    if value > supported_version:
        return ManifestInspection(newer_state, value, "manifest 版本高于当前程序支持版本")
    if value < supported_version:
        return ManifestInspection(
            StorageState.MIGRATION_REQUIRED, value, "manifest 版本低于当前程序版本"
        )
    return ManifestInspection(StorageState.CURRENT, value, "")


def read_manifest_document(path: str | Path | None) -> ManifestDocument:
    """Read a manifest file exactly once; never echo its content."""
    if path is None:
        return ManifestDocument(
            None, ManifestInspection(StorageState.MISSING, None, "manifest 不存在")
        )
    manifest_path = Path(path)
    if not manifest_path.exists():
        return ManifestDocument(
            None, ManifestInspection(StorageState.MISSING, None, "manifest 不存在")
        )
    if not manifest_path.is_file():
        return ManifestDocument(
            None,
            ManifestInspection(StorageState.UNKNOWN, None, "manifest 路径不是普通文件"),
        )
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ManifestDocument(
            None,
            ManifestInspection(StorageState.UNKNOWN, None, "manifest 无法读取或不是有效 JSON"),
        )
    if not isinstance(payload, dict):
        return ManifestDocument(
            None,
            ManifestInspection(StorageState.UNKNOWN, None, "manifest 顶层不是 JSON 对象"),
        )
    return ManifestDocument(payload, None)


def inspect_manifest(
    path: str | Path | None,
    *,
    version_key: str,
    supported_version: int,
    newer_state: StorageState,
) -> ManifestInspection:
    """Inspect a JSON manifest version without writing or echoing its content."""
    document = read_manifest_document(path)
    if document.problem is not None:
        return document.problem
    return inspect_manifest_payload(
        document.payload,
        version_key=version_key,
        supported_version=supported_version,
        newer_state=newer_state,
    )


def inspect_config_manifest(path: str | Path | None) -> ManifestInspection:
    """Inspect ``config_manifest.json`` read-only."""
    return inspect_manifest(
        path,
        version_key="config_version",
        supported_version=CONFIG_VERSION,
        newer_state=StorageState.CONFIG_NEWER,
    )


def inspect_data_manifest(path: str | Path | None) -> ManifestInspection:
    """Inspect ``data_manifest.json`` read-only."""
    return inspect_manifest(
        path,
        version_key="data_layout_version",
        supported_version=DATA_LAYOUT_VERSION,
        newer_state=StorageState.DATA_LAYOUT_NEWER,
    )


def _newer_state(states: set[StorageState]) -> StorageState | None:
    for state in (
        StorageState.DATABASE_NEWER,
        StorageState.CONFIG_NEWER,
        StorageState.DATA_LAYOUT_NEWER,
    ):
        if state in states:
            return state
    return None


def _combine_details(*inspections: SchemaInspection | ManifestInspection) -> str:
    return "；".join(
        inspection.detail
        for inspection in inspections
        if inspection.state is not StorageState.CURRENT and inspection.detail
    )


_STORAGE_PRIORITY = (
    StorageState.UNVERSIONED_LEGACY,
    StorageState.CHECKSUM_MISMATCH,
    StorageState.VERSION_TABLE_INCONSISTENT,
    StorageState.UNKNOWN,
    StorageState.MIGRATION_REQUIRED,
)


def _directory_has_other_content(directory: Path | None, ignored: set[Path]) -> bool:
    if directory is None:
        return False
    try:
        if not directory.exists():
            return False
        if not directory.is_dir():
            return True
        return any(item.resolve() not in ignored for item in directory.iterdir())
    except OSError:
        return True


def combine_storage_inspections(
    database: SchemaInspection,
    config: ManifestInspection,
    data: ManifestInspection,
    *,
    config_dir: str | Path | None = None,
    data_home: str | Path | None = None,
    ignored_paths: tuple[str | Path | None, ...] = (),
) -> StorageInspection:
    """Combine already-computed inspections into one fail-closed state.

    This helper never re-reads the database or manifests. It is shared by the
    version-level :func:`inspect_storage` probe and the full production profile
    check, so both use identical profile-completeness rules.
    """
    if database.state in {StorageState.MISSING, StorageState.EMPTY}:
        if config.state is not StorageState.MISSING or data.state is not StorageState.MISSING:
            detail = "数据库为空或缺失，但已有部分 manifest；不能当作空环境"
            return StorageInspection(StorageState.UNKNOWN, database, config, data, detail)
        ignored = {Path(path).resolve() for path in ignored_paths if path is not None}
        if _directory_has_other_content(
            Path(config_dir) if config_dir is not None else None, ignored
        ) or _directory_has_other_content(
            Path(data_home) if data_home is not None else None, ignored
        ):
            detail = "数据库为空或缺失，但 profile 目录仍有其它内容；不能当作空环境"
            return StorageInspection(StorageState.UNKNOWN, database, config, data, detail)
        return StorageInspection(database.state, database, config, data, database.detail)

    states = {database.state, config.state, data.state}
    newer = _newer_state(states)
    if newer is not None:
        return StorageInspection(
            newer, database, config, data, _combine_details(database, config, data)
        )
    if StorageState.MISSING in states and database.state is StorageState.CURRENT:
        detail = "存储 profile 不完整：数据库已存在但缺少 config 或 data manifest"
        return StorageInspection(StorageState.UNKNOWN, database, config, data, detail)
    for state in _STORAGE_PRIORITY:
        if state in states:
            detail = _combine_details(database, config, data)
            return StorageInspection(state, database, config, data, detail)
    return StorageInspection(StorageState.CURRENT, database, config, data, database.detail)


@dataclass(frozen=True)
class ProfilePaths:
    """Explicit file and directory paths that make up one storage profile."""

    db_path: str | Path
    config_manifest_path: str | Path | None
    data_manifest_path: str | Path | None
    config_dir: str | Path | None = None
    data_home: str | Path | None = None


def combine_profile_inspections(
    database: SchemaInspection,
    config: ManifestInspection,
    data: ManifestInspection,
    paths: ProfilePaths,
) -> StorageInspection:
    """Combine a profile's three inspections, ignoring its own known files."""
    return combine_storage_inspections(
        database,
        config,
        data,
        config_dir=paths.config_dir,
        data_home=paths.data_home,
        ignored_paths=(
            paths.db_path,
            paths.config_manifest_path,
            paths.data_manifest_path,
        ),
    )


def inspect_storage(
    db_path: str | Path,
    *,
    config_manifest_path: str | Path | None,
    data_manifest_path: str | Path | None,
    config_dir: str | Path | None = None,
    data_home: str | Path | None = None,
    expected_checksums: Mapping[int, str] | None = None,
    supported_db_version: int = DB_SCHEMA_VERSION,
) -> StorageInspection:
    """Probe storage versions and manifest versions (version-level screen only).

    A ``CURRENT`` result here means the version markers are consistent; it does
    **not** prove the v1 business schema or the strict manifest contract, and it
    never pairs the two manifests. Use
    :func:`quantide.migrations.profile.inspect_production_profile` for the full
    read-only production readiness decision that also requires a matching
    ``profile_id``.

    ``config_dir``/``data_home`` let callers guard the ``EMPTY``/``MISSING``
    result: a missing or zero-byte database only counts as an initialization
    candidate when the surrounding profile directories are also empty.
    """
    database = inspect_database(
        db_path,
        expected_checksums=expected_checksums,
        supported_version=supported_db_version,
    )
    config = inspect_config_manifest(config_manifest_path)
    data = inspect_data_manifest(data_manifest_path)
    paths = ProfilePaths(db_path, config_manifest_path, data_manifest_path, config_dir, data_home)
    return combine_profile_inspections(database, config, data, paths)


__all__ = [
    "ManifestDocument",
    "ManifestInspection",
    "MigrationRecord",
    "ProfilePaths",
    "SchemaInspection",
    "StorageInspection",
    "StorageState",
    "combine_profile_inspections",
    "combine_storage_inspections",
    "database_file_guard",
    "inspect_config_manifest",
    "inspect_connection",
    "inspect_data_manifest",
    "inspect_database",
    "inspect_database_with_connection",
    "inspect_manifest",
    "inspect_manifest_payload",
    "inspect_storage",
    "open_read_only_database",
    "read_manifest_document",
]
