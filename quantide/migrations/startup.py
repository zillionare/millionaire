"""Read-only storage guard for the web startup boundary.

The web factory must decide whether an already present profile may be opened
before it creates a write connection, enables WAL, builds auth tables, recovers
tasks, loads extensions or starts background work. This module performs that
decision without writing anything:

- a missing database is a fresh-start candidate only when no profile manifest
  was left behind;
- an existing database is first read as a v1 database;
- the configured data home is then located from the persisted ``app_state``
  row, or from an explicitly paired same-directory data manifest, or from an
  explicit ``QUANTIDE_DATA_HOME``; it is never guessed from the default home
  when a profile already exists;
- the full :func:`quantide.migrations.profile.inspect_production_profile`
  result is the only release gate.

A refusal carries the storage state and a fixed diagnostic. It never echoes
manifest values, tokens, account details or absolute user paths.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from quantide.config.paths import normalize_data_home
from quantide.data.schema_guard import (
    ManifestInspection,
    SchemaInspection,
    StorageInspection,
    StorageState,
    inspect_database,
    open_read_only_database,
)
from quantide.migrations.baseline import BASELINE_VERSION, PRODUCTION_REGISTRY
from quantide.migrations.errors import StorageGateError
from quantide.migrations.manifests import CONFIG_MANIFEST_NAME, DATA_MANIFEST_NAME
from quantide.migrations.profile import (
    inspect_connection_strict,
    inspect_production_profile,
    inspect_production_profile_with_connection,
)

DATABASE_FILE_NAME = "quantide.db"


class StartupStorageError(StorageGateError):
    """Startup is refused because the present storage is not a usable profile."""

    def __init__(
        self,
        state: StorageState,
        detail: str,
        *,
        stage: str = "gate",
        inspection: StorageInspection | SchemaInspection | None = None,
    ) -> None:
        super().__init__(state, detail, stage=stage, inspection=inspection)


class _InvalidDataHome(ValueError):
    """A persisted data home exists but is not a usable path."""


@dataclass(frozen=True)
class StartupProfile:
    """The storage decision for one web factory invocation."""

    config_home: Path
    db_path: Path
    data_home: Path | None
    inspection: StorageInspection | None
    fresh: bool
    initialized: bool = False


def _explicit_data_home() -> Path | None:
    """Return the data home explicitly supplied through the environment."""
    configured = os.environ.get("QUANTIDE_DATA_HOME", "").strip()
    if not configured:
        return None
    try:
        return Path(normalize_data_home(""))
    except ValueError:
        return None


def _manifest_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _profile_lock_held(config_home: Path, data_home: Path | None) -> bool:
    """Whether another process currently holds the profile initialization lock.

    The check never creates a lock file and never waits: a held lock is reported
    as ``StorageState.LOCKED`` instead of being stolen. Both the config and (when separate)
    data roots are checked because :func:`initialize_v1_profile` locks each root
    it may write. An undeterminable lock path fails closed as held.
    """
    from quantide.migrations.activity import probe_lock
    from quantide.migrations.initialize import PROFILE_LOCK_NAME

    roots = [config_home]
    if data_home is not None and data_home != config_home:
        roots.append(data_home)
    for root in roots:
        if probe_lock(root / PROFILE_LOCK_NAME) is not False:
            return True
    return False


def _persisted_data_home_from(connection: sqlite3.Connection) -> Path | None:
    """Read ``app_state.app_home`` from an existing connection, never creating."""
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'app_state'"
        ).fetchone()
        if not table:
            return None
        row = connection.execute("SELECT app_home FROM app_state WHERE id = 1").fetchone()
    except sqlite3.DatabaseError:
        return None
    if not row:
        return None
    value = str(row[0] or "").strip()
    if not value:
        return None
    try:
        return Path(normalize_data_home(value))
    except ValueError as error:
        raise _InvalidDataHome from error


def _read_persisted_data_home(db_path: Path) -> Path | None:
    """Read ``app_state.app_home`` with a read-only, non-creating connection.

    Returns ``None`` only when there is no usable persisted value. A row that
    exists but cannot be normalised is reported as unusable so the caller can
    fail closed instead of silently switching to another directory.
    """
    try:
        connection = open_read_only_database(db_path)
    except sqlite3.DatabaseError:
        return None
    try:
        return _persisted_data_home_from(connection)
    finally:
        connection.close()


def _persisted_initialized_from(connection: sqlite3.Connection) -> bool:
    """Whether the persisted wizard state is fully initialized.

    This mirrors :attr:`AppState.is_fully_initialized` without constructing the
    model, so the startup decision stays read-only and independent of the web
    process's cached state.
    """
    from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP

    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'app_state'"
        ).fetchone()
        if not table:
            return False
        row = connection.execute(
            "SELECT init_completed, init_step, app_home FROM app_state WHERE id = 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        return False
    if not row:
        return False
    completed = row[0]
    if not isinstance(completed, bool):
        completed = str(completed).lower() in {"1", "true", "yes", "on"}
    try:
        step = int(row[1] or 0)
    except (TypeError, ValueError):
        step = 0
    return bool(completed) and step >= WIZARD_FINAL_STEP and bool(str(row[2] or "").strip())


def _read_persisted_initialized(db_path: Path) -> bool:
    """Read the persisted initialization flag without creating anything."""
    try:
        connection = open_read_only_database(db_path)
    except sqlite3.DatabaseError:
        return False
    try:
        return _persisted_initialized_from(connection)
    finally:
        connection.close()


def _fallback_data_home(config_home: Path, persisted: Path | None) -> Path | None:
    if persisted is not None:
        return persisted
    same_directory = config_home / DATA_MANIFEST_NAME
    if same_directory.is_file() and not same_directory.is_symlink():
        return config_home
    return _explicit_data_home()


def _default_data_home() -> Path | None:
    """Return the effective default data home without creating it."""
    try:
        return Path(normalize_data_home(""))
    except ValueError:
        return None


def _absent_manifest(detail: str) -> ManifestInspection:
    return ManifestInspection(StorageState.MISSING, None, detail)


def _absent_database(detail: str) -> SchemaInspection:
    return SchemaInspection(StorageState.MISSING, None, None, None, detail)


def _database_inspection(db_path: Path) -> SchemaInspection:
    return inspect_database(
        db_path,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=BASELINE_VERSION,
    )


def _missing_database_inspection(
    db_path: Path,
    config_home: Path,
) -> StorageInspection:
    """Return the read-only state for a database path that is absent."""
    del db_path
    if _manifest_present(config_home / CONFIG_MANIFEST_NAME):
        return StorageInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            _absent_database("数据库不存在"),
            ManifestInspection(
                StorageState.VERSION_TABLE_INCONSISTENT,
                None,
                "配置清单存在但数据库不存在",
            ),
            _absent_manifest("数据清单不存在"),
            "配置清单存在但数据库不存在，拒绝按全新环境启动",
        )
    data_homes = [config_home, _explicit_data_home(), _default_data_home()]
    for data_home in data_homes:
        if data_home is None:
            continue
        if _manifest_present(data_home / DATA_MANIFEST_NAME):
            return StorageInspection(
                StorageState.VERSION_TABLE_INCONSISTENT,
                _absent_database("数据库不存在"),
                _absent_manifest("配置清单不存在"),
                ManifestInspection(
                    StorageState.VERSION_TABLE_INCONSISTENT,
                    None,
                    "数据清单存在但数据库不存在",
                ),
                "数据清单存在但数据库不存在，拒绝按全新环境启动",
            )
    from quantide.migrations.initialize import fresh_directory_refusal

    problem = fresh_directory_refusal(config_home)
    if problem is not None:
        return StorageInspection(
            StorageState.UNKNOWN,
            _absent_database("数据库不存在"),
            _absent_manifest("配置清单不存在"),
            _absent_manifest("数据清单不存在"),
            problem,
        )
    return StorageInspection(
        StorageState.MISSING,
        _absent_database("数据库不存在"),
        _absent_manifest("配置清单不存在"),
        _absent_manifest("数据清单不存在"),
        "数据库不存在，可作为全新初始化候选",
    )


def _newer_database_detail(inspection: SchemaInspection) -> str:
    """Describe a newer database with both versions and a recovery path."""
    data_version = inspection.migration_version
    if data_version is None:
        data_version = inspection.user_version
    shown = data_version if data_version is not None else "未知"
    return (
        f"数据库版本 {shown} 高于当前程序支持的 v{BASELINE_VERSION}；"
        "请安装支持该数据版本的更新程序，或从升级前的备份恢复，不要用旧程序继续写入"
    )


def _locate_existing_data_home(config_home: Path, db_path: Path) -> Path | None:
    # A configured profile records its data home in ``app_state``; that is the
    # directory the running app will actually read. A same-directory bootstrap
    # profile has no such row, so its explicit paired manifest is next. The
    # environment variable is only a last explicit override. The default home is
    # never guessed here.
    return _fallback_data_home(config_home, _read_persisted_data_home(db_path))


def _existing_profile(home: Path, database: Path) -> StartupProfile:
    """Validate an existing database and return its accepted profile."""
    database_inspection = _database_inspection(database)
    if (
        database_inspection.state is not StorageState.CURRENT
        or not database_inspection.checksums_verified
    ):
        raise _database_refusal(database_inspection)

    try:
        data_home = _locate_existing_data_home(home, database)
    except _InvalidDataHome:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "已配置的数据目录无法识别，拒绝改用其他目录启动",
        ) from None
    if data_home is None:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "已有数据库但无法确定已配置的数据目录，拒绝使用默认目录猜配",
        )
    if _profile_lock_held(home, data_home):
        raise StartupStorageError(
            StorageState.LOCKED,
            "另一个进程正在初始化该 profile，拒绝并发启动",
            stage="lock",
        )

    inspection = inspect_production_profile(
        database,
        config_manifest_path=home / CONFIG_MANIFEST_NAME,
        data_manifest_path=data_home / DATA_MANIFEST_NAME,
        config_dir=home,
        data_home=data_home,
    )
    if inspection.state is not StorageState.CURRENT:
        raise StartupStorageError(
            inspection.state,
            inspection.detail or "存储 profile 不是 CURRENT",
            stage="profile",
            inspection=inspection,
        )
    return StartupProfile(
        home,
        database,
        data_home,
        inspection,
        False,
        initialized=_read_persisted_initialized(database),
    )


def _database_refusal(inspection: SchemaInspection) -> StartupStorageError:
    detail = inspection.detail or "数据库不是完整的 v1 存储"
    if inspection.state is StorageState.DATABASE_NEWER:
        detail = _newer_database_detail(inspection)
    return StartupStorageError(
        inspection.state,
        detail,
        stage="database",
        inspection=inspection,
    )


def _live_database_matches(connection: sqlite3.Connection, database: Path) -> bool:
    """Whether the live connection's ``main`` database is this exact file."""
    try:
        rows = connection.execute("PRAGMA database_list").fetchall()
    except sqlite3.DatabaseError:
        return False
    for _seq, name, path in rows:
        if name != "main":
            continue
        if not path:
            return False
        try:
            return Path(path).resolve() == database.resolve()
        except OSError:
            return False
    return False


def inspect_open_startup_profile(
    connection: sqlite3.Connection,
    config_home: str | Path,
    *,
    db_path: str | Path | None = None,
) -> StartupProfile:
    """Validate a profile through a live connection the process already opened.

    Reuse is not a shortcut: the connection's real database path, applied
    history, checksums, frozen schema and both paired manifests must all reach
    ``CURRENT``. Calling ``db.init`` or checking a path is never enough.
    """
    home = Path(config_home)
    database = Path(db_path) if db_path is not None else home / DATABASE_FILE_NAME
    if not _live_database_matches(connection, database):
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "已打开的数据库不是当前启动路径，拒绝复用",
        )
    database_inspection = inspect_connection_strict(connection)
    if (
        database_inspection.state is not StorageState.CURRENT
        or not database_inspection.checksums_verified
    ):
        raise _database_refusal(database_inspection)
    try:
        data_home = _fallback_data_home(home, _persisted_data_home_from(connection))
    except _InvalidDataHome:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "已配置的数据目录无法识别，拒绝改用其他目录启动",
        ) from None
    if data_home is None:
        raise StartupStorageError(
            StorageState.UNKNOWN,
            "已有数据库但无法确定已配置的数据目录，拒绝使用默认目录猜配",
        )
    if _profile_lock_held(home, data_home):
        raise StartupStorageError(
            StorageState.LOCKED,
            "另一个进程正在初始化该 profile，拒绝并发启动",
            stage="lock",
        )
    inspection = inspect_production_profile_with_connection(
        connection,
        db_path=database,
        config_manifest_path=home / CONFIG_MANIFEST_NAME,
        data_manifest_path=data_home / DATA_MANIFEST_NAME,
        config_dir=home,
        data_home=data_home,
    )
    if inspection.state is not StorageState.CURRENT:
        raise StartupStorageError(
            inspection.state,
            inspection.detail or "存储 profile 不是 CURRENT",
            stage="profile",
            inspection=inspection,
        )
    return StartupProfile(
        home,
        database,
        data_home,
        inspection,
        False,
        initialized=_persisted_initialized_from(connection),
    )


def inspect_startup_profile(
    config_home: str | Path,
    *,
    db_path: str | Path | None = None,
) -> StartupProfile:
    """Return the read-only startup decision for ``config_home``.

    ``config_home`` is never created. When no database exists, a leftover
    config or data manifest makes the caller fail closed instead of starting a
    new profile over possible old output.
    """
    home = Path(config_home)
    database = Path(db_path) if db_path is not None else home / DATABASE_FILE_NAME

    if database.exists() or database.is_symlink():
        return _existing_profile(home, database)

    inspection = _missing_database_inspection(database, home)
    if inspection.state is not StorageState.MISSING:
        raise StartupStorageError(inspection.state, inspection.detail or "缺少数据库但存在清单残留")
    if _profile_lock_held(home, None):
        raise StartupStorageError(
            StorageState.LOCKED,
            "另一个进程正在初始化该 profile，拒绝并发启动",
            stage="lock",
        )
    # The fresh entry below creates a same-directory profile, so its data home
    # is the config home. The env-based probe above only looked for leftover
    # manifests that would make "fresh" unsafe.
    return StartupProfile(home, database, home, inspection, True)


__all__ = [
    "DATABASE_FILE_NAME",
    "StartupProfile",
    "StartupStorageError",
    "inspect_open_startup_profile",
    "inspect_startup_profile",
]
