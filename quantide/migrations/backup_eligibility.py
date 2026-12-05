"""Independent eligibility check for a migration's pre-write backup.

A candidate profile bundle is *not* accepted as a migration backup because it
declares a bundle version, carries a ``profile_core`` directory, or reports a
matching ``profile_id``. This module re-derives the facts a rollback actually
needs from the real bytes:

- the bundle passes the strict offline verifier (internal hashes/layout);
- its core part declares the three files a migration can touch
  (``database``, ``config_manifest``, ``data_manifest``);
- its config and data manifests are byte-identical to the live profile's, so
  the backup belongs to *this* profile and not a copy sharing an identifier;
- its SQLite snapshot has the same applied history, ``user_version`` and
  canonical business-table digest as the live source, so it reflects the
  current pre-migration business state rather than an older copy;
- the declared ``db_schema`` equals the plan's ``current_version``.

Only then is the bundle sufficient to roll back a migration that touches the
SQLite database and its two manifests. It is still not a complete profile
backup: market data, user files and secrets are out of scope and are never
claimed as restorable.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from quantide.data.schema_guard import StorageState, open_read_only_database
from quantide.migrations.backup_bundle import (
    CORE_DIRECTORY,
    BundleError,
    ProfileBundleManifest,
    verify_profile_bundle,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.profile_backup import (
    CONFIG_MANIFEST_RELATIVE_PATH,
    DATA_MANIFEST_RELATIVE_PATH,
    DATABASE_RELATIVE_PATH,
)

_BUSINESS_ROLES = frozenset({"database", "config_manifest", "data_manifest"})


class BackupEligibilityError(StorageGateError):
    """A bundle cannot authorize a migration write."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        state: StorageState | str = StorageState.UNKNOWN,
        stage: str = "backup",
    ) -> None:
        super().__init__(state, detail, stage=stage)
        self.code = code


@dataclass(frozen=True)
class DatabaseState:
    """Canonical, order-independent facts read from one SQLite file."""

    user_version: int
    history: tuple[tuple[int, str, str, str, str], ...]
    schema_objects: tuple[tuple[str, str, str, str], ...]
    business_digest: str
    tables: tuple[str, ...]


@dataclass(frozen=True)
class MigrationBackupEligibility:
    """A bundle proven sufficient to roll back this one migration."""

    bundle_root: Path
    from_version: int
    db_schema: int
    config_version: int
    data_layout_version: int
    business_digest: str
    roles: tuple[str, ...]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _length_prefix(payload: bytes) -> bytes:
    return len(payload).to_bytes(8, "big") + payload


def _encode_value(value: object) -> bytes:
    """Encode one SQLite value with an unambiguous type tag and byte length.

    A plain ``|`` join lets a text value that contains the separator collide
    with several columns. Prefixing every value with its type and 8-byte length
    makes the encoding self-delimiting, so ``b"a|b"`` and ``(b"a", b"b")`` can
    never hash the same.
    """
    if value is None:
        return b"N"
    if isinstance(value, bool):
        return b"B1" if value else b"B0"
    if isinstance(value, int):
        return b"I" + _length_prefix(str(value).encode("ascii"))
    if isinstance(value, float):
        return b"F" + _length_prefix(repr(value).encode("ascii"))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return b"X" + _length_prefix(bytes(value))
    return b"T" + _length_prefix(str(value).encode("utf-8"))


def _table_names(connection: sqlite3.Connection) -> tuple[str, ...]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return tuple(
        sorted(
            str(row[0])
            for row in rows
            if not str(row[0]).lower().startswith("sqlite_") and str(row[0]) != "schema_migrations"
        )
    )


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _table_digest(connection: sqlite3.Connection, table: str) -> bytes:
    columns = [
        str(row[1]) for row in connection.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
    ]
    rows = connection.execute(f"SELECT * FROM {_quote(table)}").fetchall()
    encoded = sorted(b"".join(_encode_value(value) for value in row) for row in rows)
    digest = hashlib.sha256()
    for column in columns:
        digest.update(_encode_value(column))
    for row in encoded:
        digest.update(_length_prefix(row))
    return digest.digest()


def _schema_objects(
    connection: sqlite3.Connection,
) -> tuple[tuple[str, str, str, str], ...]:
    """Return the real logical schema: tables, indexes, views and triggers.

    Row digests cannot see an index or view added after a backup, so a stale
    bundle would otherwise still authorize a write the backup cannot faithfully
    roll back. The ``sqlite_master`` SQL text captures the actual DDL (including
    index columns and uniqueness) for every user object.
    """
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL ORDER BY type, name"
    ).fetchall()
    return tuple(
        (str(kind), str(name), str(table), str(sql))
        for kind, name, table, sql in rows
        if not str(name).lower().startswith("sqlite_")
    )


def database_state(path: str | Path) -> DatabaseState:
    """Read one immutable SQLite file into canonical schema and business digests."""
    connection = open_read_only_database(path)
    try:
        user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        history = tuple(
            (int(row[0]), str(row[1]), str(row[2]), str(row[3]), str(row[4]))
            for row in connection.execute(
                "SELECT version, name, checksum, applied_at, app_version "
                "FROM schema_migrations ORDER BY version"
            ).fetchall()
        )
        tables = _table_names(connection)
        business = hashlib.sha256()
        for table in tables:
            business.update(_encode_value(table))
            business.update(_table_digest(connection, table))
        schema_objects = _schema_objects(connection)
    finally:
        connection.close()
    return DatabaseState(
        user_version=user_version,
        history=history,
        schema_objects=schema_objects,
        business_digest=business.hexdigest(),
        tables=tables,
    )


def _bundle_error(error: BundleError) -> BackupEligibilityError:
    if error.state is StorageState.MISSING:
        return BackupEligibilityError("BUNDLE_NOT_FOUND", error.detail, state=error.state)
    return BackupEligibilityError("BACKUP_INVALID", error.detail, state=error.state)


def _verify_bundle(bundle_root: Path) -> ProfileBundleManifest:
    try:
        return verify_profile_bundle(bundle_root)
    except BundleError as error:
        raise _bundle_error(error) from None


def _require_roles(manifest: ProfileBundleManifest) -> tuple[str, ...]:
    roles = tuple(item.role for item in manifest.core_files)
    if not _BUSINESS_ROLES.issubset(set(roles)):
        raise BackupEligibilityError(
            "BACKUP_SCOPE_INSUFFICIENT",
            "备份核心范围未覆盖数据库、配置清单与数据清单，不能用于迁移回滚",
        )
    return roles


def _require_manifest_bytes(
    manifest: ProfileBundleManifest, config_home: Path, data_home: Path
) -> None:
    pairs = (
        (
            manifest.root / CORE_DIRECTORY / CONFIG_MANIFEST_RELATIVE_PATH,
            config_home / "config_manifest.json",
        ),
        (
            manifest.root / CORE_DIRECTORY / DATA_MANIFEST_RELATIVE_PATH,
            data_home / "data_manifest.json",
        ),
    )
    for backup_path, live_path in pairs:
        try:
            same = _sha256(backup_path) == _sha256(live_path)
        except OSError:
            raise BackupEligibilityError(
                "BACKUP_INVALID", "无法读取备份或当前 profile 的清单", stage="backup"
            ) from None
        if not same:
            raise BackupEligibilityError(
                "BACKUP_PROFILE_MISMATCH",
                "备份清单与当前 profile 的清单字节不一致，不能证明属于当前 profile",
            )


def _require_source_state(snapshot: DatabaseState, live: DatabaseState, expected_from: int) -> None:
    if snapshot.user_version != expected_from or live.user_version != expected_from:
        raise BackupEligibilityError(
            "BACKUP_VERSION_MISMATCH",
            "备份或当前数据库的版本与迁移计划不一致",
        )
    if snapshot.history != live.history:
        raise BackupEligibilityError(
            "BACKUP_SOURCE_MISMATCH",
            "备份的迁移历史（含 applied_at 与 app_version）与当前源不一致",
        )
    # The backup must match the current logical schema exactly. Any table,
    # index, view or trigger added, removed or changed on either side since the
    # backup means the bundle no longer reflects the current pre-migration
    # source, so a set-equivalence check (not a subset) is required.
    if set(snapshot.schema_objects) != set(live.schema_objects):
        raise BackupEligibilityError(
            "BACKUP_SCHEMA_MISMATCH",
            "备份的逻辑结构（表/索引/视图/触发器）与当前源不完全一致，不能作为本次迁移的迁前备份",
        )
    if snapshot.business_digest != live.business_digest:
        raise BackupEligibilityError(
            "BACKUP_SOURCE_MISMATCH",
            "备份的业务数据与当前源不一致，不能作为本次迁移的迁前备份",
        )


def verify_migration_backup(
    bundle_root: str | Path,
    *,
    config_home: str | Path,
    data_home: str | Path,
    db_path: str | Path,
    expected_from: int,
) -> MigrationBackupEligibility:
    """Return eligibility or raise ``BackupEligibilityError``.

    Every fact is re-derived from bytes; no manifest flag, path or identifier
    alone authorizes the write. The caller still holds the profile stop locks
    and re-runs this check under the migration lock.
    """
    config = Path(config_home)
    data = Path(data_home)
    manifest = _verify_bundle(Path(bundle_root))
    roles = _require_roles(manifest)
    if manifest.versions.get("db_schema") != expected_from:
        raise BackupEligibilityError(
            "BACKUP_VERSION_MISMATCH", "备份声明的数据库版本与迁移计划不一致"
        )
    _require_manifest_bytes(manifest, config, data)
    try:
        snapshot = database_state(manifest.root / CORE_DIRECTORY / DATABASE_RELATIVE_PATH)
        live = database_state(db_path)
    except (sqlite3.Error, OSError):
        raise BackupEligibilityError(
            "BACKUP_INVALID", "无法读取备份或当前数据库以核对业务状态"
        ) from None
    _require_source_state(snapshot, live, expected_from)
    return MigrationBackupEligibility(
        bundle_root=manifest.root,
        from_version=expected_from,
        db_schema=int(manifest.versions["db_schema"]),
        config_version=int(manifest.versions["config"]),
        data_layout_version=int(manifest.versions["data_layout"]),
        business_digest=live.business_digest,
        roles=roles,
    )


__all__ = [
    "BackupEligibilityError",
    "DatabaseState",
    "MigrationBackupEligibility",
    "database_state",
    "verify_migration_backup",
]
