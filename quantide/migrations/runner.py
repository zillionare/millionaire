"""Read-only migration planning and a lock-guarded transactional applier.

Planning always inspects the database through ``schema_guard`` with the real
registry checksums and refuses to proceed unless applied history was verified.
Execution accepts only an explicit SQLite path, re-checks the plan under a
cross-process lock, and applies one migration per SQLite transaction. Apply and
verify callbacks cannot commit, roll back, run scripts or attach databases; a
verify callback cannot write at all.
"""

from __future__ import annotations

import datetime
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from filelock import FileLock, Timeout

from quantide.config.branding import get_runtime_version
from quantide.data.schema_guard import (
    SCHEMA_MIGRATIONS_TABLE,
    SchemaInspection,
    StorageState,
    inspect_connection,
    inspect_database,
)
from quantide.migrations.registry import (
    Migration,
    MigrationContext,
    MigrationRegistry,
)
from quantide.storage_versions import MIN_SUPPORTED_DB_SCHEMA

Authorizer = Callable[[int, str | None, str | None, str | None, str | None], int]


class RunnerState(StrEnum):
    """Execution-only states that are not read-only storage states."""

    LOCKED = "LOCKED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class MigrationPlan:
    """A read-only migration plan derived from verified applied history."""

    state: StorageState
    current_version: int
    target_version: int
    pending: tuple[Migration, ...]
    detail: str
    checksums_verified: bool

    @property
    def needs_backup(self) -> bool:
        """Whether pending migrations should be backed up before execution."""
        return bool(self.pending)


@dataclass(frozen=True)
class MigrationResult:
    """Outcome of a successful (or no-op) migration run."""

    from_version: int
    to_version: int
    applied: tuple[str, ...]
    backup_dir: str | None
    duration_ms: int


class MigrationError(RuntimeError):
    """A migration was rejected or failed, with version and stage diagnostics.

    ``applied`` lists the migrations that already committed before this failure
    (one transaction per migration), and ``stored_version`` is the version the
    database is actually left at. A failed step rolls back only its own
    transaction, so an earlier committed step stays applied; callers must report
    that partial state instead of pretending nothing changed.
    """

    def __init__(
        self,
        state: StorageState | RunnerState,
        detail: str,
        *,
        version: int | None = None,
        stage: str | None = None,
        rolled_back: bool | None = None,
        applied: tuple[str, ...] = (),
        stored_version: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.state = state
        self.detail = detail
        self.version = version
        self.stage = stage
        self.rolled_back = rolled_back
        self.applied = applied
        self.stored_version = stored_version


def _read_applied_history(path: Path) -> tuple[tuple[int, str, str], ...]:
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    try:
        rows = connection.execute(
            f"SELECT version, name, checksum FROM {SCHEMA_MIGRATIONS_TABLE} ORDER BY version"
        ).fetchall()
    finally:
        connection.close()
    history: list[tuple[int, str, str]] = []
    for row in rows:
        version, name, checksum = row[0], row[1], row[2]
        if type(version) is not int or not isinstance(name, str) or not isinstance(checksum, str):
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "迁移历史在规划期间发生变化，拒绝生成计划",
            )
        history.append((version, name, checksum))
    return tuple(history)


def _verify_applied_names(path: Path, registry: MigrationRegistry, current_version: int) -> None:
    expected = tuple(
        migration for migration in registry.migrations if migration.version <= current_version
    )
    actual = _read_applied_history(path)
    if len(actual) != len(expected):
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "已应用迁移数量与注册表历史不一致",
        )
    for (version, name, checksum), migration in zip(actual, expected, strict=True):
        if version != migration.version:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "已应用迁移版本与注册表历史不一致",
            )
        if checksum != migration.checksum:
            raise MigrationError(
                StorageState.CHECKSUM_MISMATCH,
                f"v{version} 已应用迁移校验和与注册表不一致",
            )
        if name != migration.name:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v{version} 已应用迁移名称与注册表不一致，不能视为当前",
            )


def _plan_from_inspection(
    path: Path,
    registry: MigrationRegistry,
    inspection: SchemaInspection,
) -> MigrationPlan:
    if inspection.state not in (
        StorageState.CURRENT,
        StorageState.MIGRATION_REQUIRED,
    ):
        raise MigrationError(inspection.state, inspection.detail or "数据库不满足迁移前置条件")
    if not inspection.checksums_verified:
        raise MigrationError(
            StorageState.CHECKSUM_MISMATCH,
            "已应用迁移历史未通过校验，拒绝生成迁移计划",
        )
    current = inspection.migration_version
    if current is None or current < MIN_SUPPORTED_DB_SCHEMA:
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "数据库缺少可核验的已应用迁移版本",
        )
    _verify_applied_names(path, registry, current)
    pending = tuple(migration for migration in registry.migrations if migration.version > current)
    if inspection.state is StorageState.CURRENT:
        if pending:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "数据库版本与注册表最新版本不一致",
            )
        detail = ""
    else:
        if not pending:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "数据库需要迁移但注册表没有待执行版本",
            )
        if pending[0].version != current + 1 or pending[-1].version != registry.latest_version:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "待执行迁移与已应用历史不连续",
            )
        detail = "待执行迁移：" + ", ".join(
            f"v{migration.version} {migration.name}" for migration in pending
        )
    return MigrationPlan(
        state=inspection.state,
        current_version=current,
        target_version=registry.latest_version,
        pending=pending,
        detail=detail,
        checksums_verified=True,
    )


def plan_migrations(db_path: str | Path, *, registry: MigrationRegistry) -> MigrationPlan:
    """Inspect applied history read-only and return a verified migration plan."""
    if not registry.migrations:
        raise MigrationError(StorageState.UNKNOWN, "迁移注册表为空，不能规划或执行迁移")
    path = Path(db_path)
    inspection = inspect_database(
        path,
        expected_checksums=registry.expected_checksums(),
        supported_version=registry.latest_version,
    )
    return _plan_from_inspection(path, registry, inspection)


_TRANSACTION_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_DETACH,
    }
)
_WRITE_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_CREATE_TEMP_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_INDEX,
        sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
        sqlite3.SQLITE_CREATE_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_DROP_VTABLE,
        sqlite3.SQLITE_DROP_TEMP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_INDEX,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_REINDEX,
        sqlite3.SQLITE_ANALYZE,
    }
)
_WRITE_PRAGMAS = frozenset(
    {
        "application_id",
        "auto_vacuum",
        "cache_size",
        "defer_foreign_keys",
        "foreign_keys",
        "incremental_vacuum",
        "journal_mode",
        "legacy_file_format",
        "locking_mode",
        "max_page_count",
        "mmap_size",
        "optimize",
        "page_size",
        "recursive_triggers",
        "schema_version",
        "secure_delete",
        "temp_store",
        "user_version",
        "wal_checkpoint",
        "writable_schema",
    }
)


def _touches_migration_table(action: int, arg1: str | None, arg2: str | None) -> bool:
    if action not in _WRITE_ACTIONS:
        return False
    return SCHEMA_MIGRATIONS_TABLE in {arg1, arg2}


def _write_authorizer(
    action: int, arg1: str | None, arg2: str | None, db_name: str | None, source: str | None
) -> int:
    del db_name, source
    if action in _TRANSACTION_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and arg2 is not None:
        return sqlite3.SQLITE_DENY
    if _touches_migration_table(action, arg1, arg2):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _read_only_authorizer(
    action: int, arg1: str | None, arg2: str | None, db_name: str | None, source: str | None
) -> int:
    del db_name, source
    if action in _TRANSACTION_ACTIONS or action in _WRITE_ACTIONS:
        return sqlite3.SQLITE_DENY
    if (
        action == sqlite3.SQLITE_PRAGMA
        and arg2 is not None
        and (arg1 or "").lower() in _WRITE_PRAGMAS
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def _authorizing(connection: sqlite3.Connection, authorizer: Authorizer) -> Iterator[None]:
    connection.set_authorizer(authorizer)
    try:
        yield
    finally:
        connection.set_authorizer(None)


def _rollback(connection: sqlite3.Connection) -> bool:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        return not connection.in_transaction
    except sqlite3.Error:
        return False


def _require_transaction(connection: sqlite3.Connection, migration: Migration) -> None:
    if not connection.in_transaction:
        raise RuntimeError(f"v{migration.version} 的迁移代码结束了 SQLite 事务")


def _assert_read_int(connection: sqlite3.Connection, statement: str) -> int:
    value = connection.execute(statement).fetchone()[0]
    if type(value) is not int:
        raise RuntimeError("迁移事务内读到的版本不是整数")
    return value


def _assert_foreign_keys(connection: sqlite3.Connection) -> None:
    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"存在 {len(violations)} 条外键不一致记录")


def _assert_user_version(connection: sqlite3.Connection, migration: Migration) -> None:
    if _assert_read_int(connection, "PRAGMA user_version") != migration.version:
        raise RuntimeError(f"v{migration.version} 的 PRAGMA user_version 写入后复核失败")


HistoryRow = tuple[int, str, str, str, str]


def _read_history_with_audit(
    connection: sqlite3.Connection,
) -> tuple[HistoryRow, ...]:
    rows = connection.execute(
        f"SELECT version, name, checksum, applied_at, app_version "
        f"FROM {SCHEMA_MIGRATIONS_TABLE} ORDER BY version"
    ).fetchall()
    history: list[HistoryRow] = []
    for row in rows:
        version = row[0]
        name, checksum, applied_at, app_version = row[1], row[2], row[3], row[4]
        if type(version) is not int:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "迁移历史记录版本类型不合法",
            )
        if not all(
            isinstance(value, str) and value.strip()
            for value in (name, checksum, applied_at, app_version)
        ):
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "迁移历史记录类型或审计字段不合法",
            )
        history.append((version, name, checksum, applied_at, app_version))
    return tuple(history)


def _check_locked_history(
    connection: sqlite3.Connection,
    registry: MigrationRegistry,
    expected_version: int,
) -> tuple[HistoryRow, ...]:
    if _assert_read_int(connection, "PRAGMA user_version") != expected_version:
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "锁内重读的 PRAGMA user_version 与迁移计划不一致",
        )
    history = _read_history_with_audit(connection)
    expected = registry.migrations[:expected_version]
    if len(history) != len(expected):
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "锁内重读的已应用迁移数量与注册表历史不一致",
        )
    for record, migration in zip(history, expected, strict=True):
        version, name, checksum = record[0], record[1], record[2]
        if version != migration.version:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "锁内重读的迁移版本与注册表历史不一致",
            )
        if checksum != migration.checksum:
            raise MigrationError(
                StorageState.CHECKSUM_MISMATCH,
                f"v{version} 已应用迁移校验和与注册表不一致",
            )
        if name != migration.name:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v{version} 已应用迁移名称与注册表不一致",
            )
    return history


def _assert_history_unchanged(
    connection: sqlite3.Connection,
    baseline: tuple[HistoryRow, ...],
    migration: Migration,
) -> None:
    history = _read_history_with_audit(connection)
    if len(history) != len(baseline) + 1:
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            f"v{migration.version} 提交前已应用迁移记录数量发生变化",
        )
    if history[: len(baseline)] != baseline:
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            f"v{migration.version} 提交前已应用迁移历史被改写或删除",
        )
    new_record = history[-1]
    if new_record[:3] != (migration.version, migration.name, migration.checksum):
        raise MigrationError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            f"v{migration.version} 提交前新增迁移记录与注册表不一致",
        )


def _insert_record(connection: sqlite3.Connection, migration: Migration, app_version: str) -> None:
    applied_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    connection.execute(
        f"INSERT INTO {SCHEMA_MIGRATIONS_TABLE} "
        "(version, name, checksum, applied_at, app_version) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            migration.version,
            migration.name,
            migration.checksum,
            applied_at,
            app_version,
        ),
    )


def _apply_step(
    connection: sqlite3.Connection,
    migration: Migration,
    context: MigrationContext,
    registry: MigrationRegistry,
    expected_version: int,
) -> None:
    stage = "begin"
    try:
        connection.execute("BEGIN IMMEDIATE")
        stage = "history"
        baseline = _check_locked_history(connection, registry, expected_version)
        stage = "precheck"
        _assert_foreign_keys(connection)
        stage = "apply"
        with _authorizing(connection, _write_authorizer):
            migration.apply(connection, context)
        _require_transaction(connection, migration)
        stage = "record"
        _insert_record(connection, migration, context.app_version)
        stage = "user_version"
        connection.execute(f"PRAGMA user_version = {migration.version}")
        stage = "verify"
        with _authorizing(connection, _read_only_authorizer):
            migration.verify(connection, context)
            _assert_user_version(connection, migration)
        stage = "history_guard"
        with _authorizing(connection, _read_only_authorizer):
            _assert_history_unchanged(connection, baseline, migration)
        stage = "foreign_key_check"
        with _authorizing(connection, _read_only_authorizer):
            _assert_foreign_keys(connection)
        _require_transaction(connection, migration)
        stage = "commit"
        connection.execute("COMMIT")
    except MigrationError as error:
        rolled_back = _rollback(connection)
        if error.version is None:
            error.version = migration.version
        if error.stage is None:
            error.stage = stage
        error.rolled_back = rolled_back
        raise
    except Exception as error:
        rolled_back = _rollback(connection)
        raise MigrationError(
            RunnerState.FAILED,
            f"v{migration.version} {migration.name} 在 {stage} 阶段失败：{type(error).__name__}",
            version=migration.version,
            stage=stage,
            rolled_back=rolled_back,
        ) from error


def _assert_current(connection: sqlite3.Connection, registry: MigrationRegistry) -> None:
    inspection = inspect_connection(
        connection,
        expected_checksums=registry.expected_checksums(),
        supported_version=registry.latest_version,
    )
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise MigrationError(
            RunnerState.FAILED,
            "迁移完成后版本复核未通过",
            stage="post_check",
            rolled_back=False,
        )


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _assert_distinct_lock_path(path: Path, lock_path: Path) -> None:
    try:
        same_path = path.resolve() == lock_path.resolve()
    except OSError as error:
        raise MigrationError(
            RunnerState.FAILED,
            f"无法解析迁移锁路径：{error}",
            stage="lock",
        ) from error
    if same_path:
        raise MigrationError(
            RunnerState.FAILED,
            "迁移锁文件不能与数据库文件同址",
            stage="lock",
        )


def _apply_plan(
    path: Path,
    registry: MigrationRegistry,
    plan: MigrationPlan,
    app_version: str | None,
    started: float,
) -> MigrationResult:
    context = MigrationContext(
        app_version=app_version or get_runtime_version(),
        config_dir="",
        data_home="",
        backup_dir="",
    )
    connection = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
    applied: list[str] = []
    expected_version = plan.current_version
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        for migration in plan.pending:
            _apply_step(
                connection,
                migration,
                context,
                registry,
                expected_version,
            )
            applied.append(migration.name)
            expected_version = migration.version
        _assert_current(connection, registry)
    except MigrationError as error:
        # One transaction per migration: the failing step rolled back, but any
        # earlier step in this plan already committed. Report that real state.
        error.applied = tuple(applied)
        error.stored_version = expected_version
        raise
    finally:
        connection.close()
    return MigrationResult(
        plan.current_version,
        expected_version,
        tuple(applied),
        None,
        _elapsed_ms(started),
    )


def apply_migrations(
    db_path: str | Path,
    *,
    registry: MigrationRegistry,
    lock_path: str | Path,
    app_version: str | None = None,
    lock_timeout: float = 0.0,
    pre_write: Callable[[MigrationPlan], None] | None = None,
) -> MigrationResult:
    """Apply pending migrations to one explicit SQLite file under a lock.

    ``pre_write`` runs after the cross-process lock is held and the plan has
    been re-read under it, immediately before the first migration transaction.
    It is where a caller re-verifies a rollback backup against the live source
    without a window: raising aborts before any write, and the lock is still
    released normally.
    """
    started = time.monotonic()
    path = Path(db_path)
    _assert_distinct_lock_path(path, Path(lock_path))
    plan = plan_migrations(path, registry=registry)
    if not plan.pending:
        return MigrationResult(
            plan.current_version,
            plan.current_version,
            (),
            None,
            _elapsed_ms(started),
        )

    lock = FileLock(str(lock_path), timeout=lock_timeout)
    try:
        lock.acquire()
    except Timeout as error:
        raise MigrationError(
            RunnerState.LOCKED,
            "另一个迁移进程正在执行，未取得迁移锁",
            stage="lock",
        ) from error
    except OSError as error:
        raise MigrationError(
            RunnerState.FAILED,
            f"无法获取迁移锁：{error}",
            stage="lock",
        ) from error
    try:
        locked_plan = plan_migrations(path, registry=registry)
        if not locked_plan.pending:
            return MigrationResult(
                locked_plan.current_version,
                locked_plan.current_version,
                (),
                None,
                _elapsed_ms(started),
            )
        if pre_write is not None:
            pre_write(locked_plan)
        return _apply_plan(path, registry, locked_plan, app_version, started)
    finally:
        lock.release()


__all__ = [
    "MigrationError",
    "MigrationPlan",
    "MigrationResult",
    "RunnerState",
    "apply_migrations",
    "plan_migrations",
]
