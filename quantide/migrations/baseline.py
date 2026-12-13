"""Frozen v1 application schema and the fresh-install database builder.

The SQL below is the immutable storage v1 contract. ``BASELINE_CHECKSUM`` is
derived from it, so any edit changes the production registry and is rejected by
the pinned-checksum test. It is intentionally independent of ``sqlite_utils``:
the builder never runs ``SQLiteDB._init_tables`` (which drops tables and adds
columns in place) against an existing database.

``create_v1_database`` only targets a path that does not exist yet. It builds a
complete v1 database in a private staging file next to the target, verifies it
read-only, then publishes it with a non-overwriting hard link. A validated v1
target is an idempotent no-op; anything else is refused without modification.
"""

from __future__ import annotations

import datetime
import functools
import os
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from quantide.config.branding import get_runtime_version
from quantide.config.output_paths import external_runtime_path
from quantide.core.kernel_lock import HeldLock, LockBusy, LockUnavailable, acquire_persistent_lock
from quantide.data.schema_guard import (
    SchemaInspection,
    StorageState,
    inspect_database,
)
from quantide.migrations.registry import (
    Migration,
    MigrationContext,
    MigrationRegistry,
    compute_checksum,
)

BASELINE_VERSION = 1
BASELINE_NAME = "v1_baseline"

_SCHEMA_MIGRATIONS = (
    "CREATE TABLE schema_migrations ("
    "version INTEGER PRIMARY KEY, "
    "name TEXT NOT NULL, "
    "checksum TEXT NOT NULL, "
    "applied_at TEXT NOT NULL, "
    "app_version TEXT NOT NULL)"
)

_APP_STATE = """CREATE TABLE app_state (
    id INTEGER PRIMARY KEY,
    init_completed INTEGER,
    init_started_at TEXT,
    init_completed_at TEXT,
    init_version INTEGER,
    init_step INTEGER,
    app_home TEXT,
    factor_dir TEXT,
    strategy_dir TEXT,
    app_host TEXT,
    app_port INTEGER,
    app_prefix TEXT,
    gateway_server TEXT,
    gateway_port INTEGER,
    gateway_base_url TEXT,
    gateway_scheme TEXT,
    gateway_api_key TEXT,
    gateway_username TEXT,
    gateway_password TEXT,
    gateway_timeout INTEGER,
    gateway_enabled INTEGER,
    runtime_mode TEXT,
    runtime_broker_adapter TEXT,
    livequote_mode TEXT,
    notify_dingtalk_access_token TEXT,
    notify_dingtalk_secret TEXT,
    notify_dingtalk_keyword TEXT,
    notify_mail_to TEXT,
    notify_mail_from TEXT,
    notify_mail_server TEXT,
    epoch TEXT,
    data_source TEXT,
    data_source_selected INTEGER,
    cheat_on_close_lead_minutes INTEGER,
    tushare_token TEXT,
    history_years INTEGER,
    minute30_mode TEXT,
    history_start_date TEXT,
    created_at TEXT,
    updated_at TEXT
)"""

_ORDERS = """CREATE TABLE orders (
    portfolio_id TEXT,
    asset TEXT,
    side INTEGER,
    shares FLOAT,
    bid_type INTEGER,
    tm TEXT,
    price FLOAT,
    filled FLOAT,
    foid TEXT,
    cid TEXT,
    status INTEGER,
    status_msg TEXT,
    qtoid TEXT PRIMARY KEY,
    error TEXT,
    extra TEXT
)"""

_TRADES = """CREATE TABLE trades (
    portfolio_id TEXT,
    tid TEXT PRIMARY KEY,
    qtoid TEXT REFERENCES orders(qtoid),
    foid TEXT,
    asset TEXT,
    shares FLOAT,
    price FLOAT,
    amount FLOAT,
    tm TEXT,
    side INTEGER,
    cid TEXT,
    fee FLOAT
)"""

_POSITIONS = """CREATE TABLE positions (
    portfolio_id TEXT,
    dt TEXT,
    asset TEXT,
    shares FLOAT,
    avail FLOAT,
    price FLOAT,
    profit FLOAT,
    mv FLOAT,
    PRIMARY KEY (portfolio_id, dt, asset)
)"""

_ASSETS = """CREATE TABLE assets (
    portfolio_id TEXT,
    dt TEXT,
    principal FLOAT,
    cash FLOAT,
    frozen_cash FLOAT,
    market_value FLOAT,
    total FLOAT,
    PRIMARY KEY (portfolio_id, dt)
)"""

_PORTFOLIOS = """CREATE TABLE portfolios (
    portfolio_id TEXT PRIMARY KEY,
    kind INTEGER,
    start TEXT,
    name TEXT,
    info TEXT,
    end TEXT,
    status INTEGER
)"""

_STRATEGY_LOGS = """CREATE TABLE strategy_logs (
    portfolio_id TEXT REFERENCES portfolios(portfolio_id),
    dt TEXT,
    key TEXT,
    value FLOAT,
    extra TEXT,
    PRIMARY KEY (portfolio_id, dt, key)
)"""

_BACKTEST_LOGS = """CREATE TABLE backtest_logs (
    event_id TEXT PRIMARY KEY,
    portfolio_id TEXT REFERENCES portfolios(portfolio_id),
    dt TEXT,
    level TEXT,
    source TEXT,
    message TEXT,
    extra TEXT
)"""

_STRATEGY_CONFIG = """CREATE TABLE strategy_config (
    id TEXT PRIMARY KEY,
    key TEXT,
    value TEXT,
    updated_at TEXT
)"""

_STRATEGY_INFO = """CREATE TABLE strategy_info (
    id TEXT PRIMARY KEY,
    name TEXT,
    module_path TEXT,
    file_path TEXT,
    description TEXT,
    version TEXT,
    params TEXT,
    scan_dir TEXT,
    scanned_at TEXT,
    strategy_type TEXT
)"""

_DATA_SYNC_TASKS = """CREATE TABLE data_sync_tasks (
    task_id TEXT PRIMARY KEY,
    status TEXT,
    stages TEXT,
    params TEXT,
    progress INTEGER,
    message TEXT,
    error TEXT,
    created_at TEXT,
    started_at TEXT,
    finished_at TEXT
)"""

_POSITION_SNAPSHOTS = """CREATE TABLE position_snapshots (
    portfolio_id TEXT NOT NULL,
    dt TEXT NOT NULL,
    PRIMARY KEY (portfolio_id, dt)
)"""

BASELINE_STATEMENTS: tuple[str, ...] = (
    _SCHEMA_MIGRATIONS,
    _APP_STATE,
    _ORDERS,
    _TRADES,
    _POSITIONS,
    _ASSETS,
    _PORTFOLIOS,
    _STRATEGY_LOGS,
    _BACKTEST_LOGS,
    _STRATEGY_CONFIG,
    _STRATEGY_INFO,
    _DATA_SYNC_TASKS,
    _POSITION_SNAPSHOTS,
    "CREATE UNIQUE INDEX idx_assets_portfolio_id_dt ON assets(portfolio_id, dt)",
    "CREATE INDEX idx_backtest_logs_portfolio_id_dt ON backtest_logs(portfolio_id, dt)",
    "CREATE INDEX idx_data_sync_tasks_status ON data_sync_tasks(status)",
    "CREATE UNIQUE INDEX idx_orders_qtoid_tm ON orders(qtoid, tm)",
    "CREATE UNIQUE INDEX idx_portfolios_portfolio_id ON portfolios(portfolio_id)",
    "CREATE INDEX idx_positions_portfolio_id_asset_dt ON positions(portfolio_id, asset, dt)",
    "CREATE UNIQUE INDEX idx_strategy_config_key ON strategy_config(key)",
    "CREATE UNIQUE INDEX idx_strategy_info_name ON strategy_info(name)",
    "CREATE UNIQUE INDEX idx_strategy_logs_portfolio_id_dt_key "
    "ON strategy_logs(portfolio_id, dt, key)",
    "CREATE INDEX idx_trades_qtoid ON trades(qtoid)",
    "CREATE UNIQUE INDEX idx_trades_tid_tm ON trades(tid, tm)",
)

BASELINE_SQL = ";\n".join(BASELINE_STATEMENTS)
BASELINE_CHECKSUM = compute_checksum(BASELINE_SQL)
_FROZEN_STATEMENTS = BASELINE_STATEMENTS

BASELINE_TABLES: tuple[str, ...] = (
    "schema_migrations",
    "app_state",
    "orders",
    "trades",
    "positions",
    "assets",
    "portfolios",
    "strategy_logs",
    "backtest_logs",
    "strategy_config",
    "strategy_info",
    "data_sync_tasks",
    "position_snapshots",
)


class BaselineError(RuntimeError):
    """A fresh v1 database could not be created without touching user data."""

    def __init__(self, state: StorageState | str, detail: str) -> None:
        super().__init__(detail)
        self.state = state
        self.detail = detail


def _apply_v1(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    for statement in BASELINE_STATEMENTS:
        connection.execute(statement)


@dataclass(frozen=True)
class _Column:
    name: str
    type: str
    not_null: bool
    primary_key: int
    default: object


@dataclass(frozen=True)
class _ForeignKey:
    source: str
    target_table: str
    target_column: str
    on_update: str
    on_delete: str


@dataclass(frozen=True)
class _IndexColumn:
    name: str | None
    descending: bool
    collation: str


@dataclass(frozen=True)
class _Index:
    name: str
    table: str
    unique: bool
    partial: bool
    columns: tuple[_IndexColumn, ...]


@dataclass(frozen=True)
class _TableShape:
    columns: tuple[_Column, ...]
    foreign_keys: tuple[_ForeignKey, ...]


@functools.lru_cache(maxsize=1)
def _reference_shape() -> dict[str, _TableShape]:
    """Build the canonical v1 shape from the frozen SQL, never from a live DB."""
    connection = sqlite3.connect(":memory:")
    try:
        for statement in _FROZEN_STATEMENTS:
            connection.execute(statement)
        return {table: _read_shape(connection, table) for table in BASELINE_TABLES}
    finally:
        connection.close()


@functools.lru_cache(maxsize=1)
def _reference_indexes() -> tuple[_Index, ...]:
    connection = sqlite3.connect(":memory:")
    try:
        for statement in _FROZEN_STATEMENTS:
            connection.execute(statement)
        return _read_indexes(connection, set(BASELINE_TABLES))
    finally:
        connection.close()


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _read_shape(connection: sqlite3.Connection, table: str) -> _TableShape:
    quoted = _quoted(table)
    columns = tuple(
        _Column(
            name=str(row[1]),
            type=str(row[2] or "").upper(),
            not_null=bool(row[3]),
            primary_key=int(row[5]),
            default=row[4],
        )
        for row in connection.execute(f"PRAGMA table_info({quoted})")
    )
    foreign_keys = tuple(
        _ForeignKey(
            source=str(row[3]),
            target_table=str(row[2]),
            target_column=str(row[4]),
            on_update=str(row[5]).upper(),
            on_delete=str(row[6]).upper(),
        )
        for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")
    )
    return _TableShape(columns=columns, foreign_keys=foreign_keys)


def _read_indexes(connection: sqlite3.Connection, tables: set[str]) -> tuple[_Index, ...]:
    indexes: list[_Index] = []
    for row in connection.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
    ):
        name, table = str(row[0]), str(row[1])
        if table not in tables:
            continue
        list_rows = {
            str(item[1]): item
            for item in connection.execute(f"PRAGMA index_list({_quoted(table)})")
        }
        listed = list_rows.get(name)
        if listed is None:
            continue
        xinfo = [
            item
            for item in connection.execute(f"PRAGMA index_xinfo({_quoted(name)})")
            if int(item[5]) == 1
        ]
        columns = tuple(
            _IndexColumn(
                name=str(item[2]) if item[2] is not None else None,
                descending=bool(item[3]),
                collation=str(item[4]).upper(),
            )
            for item in sorted(xinfo, key=lambda item: int(item[0]))
        )
        indexes.append(
            _Index(
                name=name,
                table=table,
                unique=bool(listed[2]),
                partial=bool(listed[4]) if len(listed) > 4 else False,
                columns=columns,
            )
        )
    return tuple(sorted(indexes, key=lambda index: index.name))


def _check_required_columns(table: str, actual: _TableShape, expected: _TableShape) -> None:
    actual_by_name = {column.name: column for column in actual.columns}
    for column in expected.columns:
        found = actual_by_name.get(column.name)
        if found is None:
            raise BaselineError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v1 结构缺失：{table}.{column.name} 列不存在",
            )
        if found != column:
            raise BaselineError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v1 结构不一致：{table}.{column.name} 列定义与冻结基线不同",
            )


def _check_required_foreign_keys(table: str, actual: _TableShape, expected: _TableShape) -> None:
    actual_keys = set(actual.foreign_keys)
    for key in expected.foreign_keys:
        if key not in actual_keys:
            raise BaselineError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v1 结构缺失：{table} 缺少外键 "
                f"{key.source} -> {key.target_table}.{key.target_column}",
            )


def _check_required_indexes(connection: sqlite3.Connection, tables: set[str]) -> None:
    actual = {index.name: index for index in _read_indexes(connection, tables)}
    for expected in _reference_indexes():
        found = actual.get(expected.name)
        if found is None:
            raise BaselineError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v1 结构缺失：索引 {expected.name} 不存在",
            )
        if found != expected:
            raise BaselineError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v1 结构不一致：索引 {expected.name} 定义与冻结基线不同",
            )


def _check_migration_row(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()
    if len(rows) != 1:
        raise BaselineError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            f"v1 迁移记录必须恰好一行，实际 {len(rows)} 行",
        )
    version, name, checksum = rows[0]
    if (version, name, checksum) != (
        BASELINE_VERSION,
        BASELINE_NAME,
        BASELINE_CHECKSUM,
    ):
        raise BaselineError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "v1 迁移记录与冻结基线不一致",
        )
    if connection.execute("PRAGMA user_version").fetchone()[0] != BASELINE_VERSION:
        raise BaselineError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "v1 数据库 PRAGMA user_version 不是 1",
        )


def verify_v1_schema(connection: sqlite3.Connection) -> None:
    """Raise ``BaselineError`` unless the connection is an intact v1 database.

    Extra tables, extra columns and extra indexes are tolerated so fact data and
    future non-conflicting objects do not block startup. Missing or altered
    required tables, columns, primary keys, foreign keys or indexes are refused;
    nothing is added or rebuilt.
    """
    tables = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    expected_shape = _reference_shape()
    for table, expected in expected_shape.items():
        if table not in tables:
            raise BaselineError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"v1 结构缺失：{table} 表不存在",
            )
        actual = _read_shape(connection, table)
        _check_required_columns(table, actual, expected)
        _check_required_foreign_keys(table, actual, expected)
    _check_required_indexes(connection, set(expected_shape))
    _check_migration_row(connection)


def _verify_v1(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    verify_v1_schema(connection)


PRODUCTION_REGISTRY = MigrationRegistry(
    (
        Migration(
            version=BASELINE_VERSION,
            name=BASELINE_NAME,
            checksum=BASELINE_CHECKSUM,
            apply=_apply_v1,
            verify=_verify_v1,
        ),
    )
)


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _staging_path(target: Path) -> Path:
    return target.with_name(f".{target.name}.v1-{uuid.uuid4().hex}.tmp")


def _build_staging(staging: Path, app_version: str) -> None:
    connection = sqlite3.connect(str(staging), isolation_level=None)
    try:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.execute("BEGIN IMMEDIATE")
        for statement in BASELINE_STATEMENTS:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (?, ?, ?, ?, ?)",
            (BASELINE_VERSION, BASELINE_NAME, BASELINE_CHECKSUM, _now(), app_version),
        )
        connection.execute(f"PRAGMA user_version = {BASELINE_VERSION}")
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def _open_read_only(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def _verify_read_only(path: Path) -> SchemaInspection:
    inspection = inspect_database(
        path,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=BASELINE_VERSION,
    )
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise BaselineError(
            inspection.state,
            f"v1 数据库未通过只读版本校验：{inspection.detail}",
        )
    connection = _open_read_only(path)
    try:
        verify_v1_schema(connection)
    except BaselineError:
        raise
    except sqlite3.DatabaseError as error:
        raise BaselineError(StorageState.UNKNOWN, f"v1 结构校验无法读取数据库：{error}") from error
    finally:
        connection.close()
    return inspection


def _verify_staging(staging: Path) -> None:
    _verify_read_only(staging)


def _publish(staging: Path, target: Path) -> None:
    """Publish ``staging`` at ``target`` with an atomic non-overwriting link.

    ``os.link`` is the only primitive used. If the platform cannot hard-link in
    this directory, the build is refused: there is no check-then-replace or
    placeholder path that could overwrite a file created by another process.
    """
    try:
        os.link(staging, target)
    except FileExistsError:
        raise
    except OSError as error:
        raise BaselineError(
            StorageState.UNKNOWN,
            f"平台不支持原子且不覆盖的发布方式，拒绝创建数据库：{error}",
        ) from error


def _cleanup(staging: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        staging.with_name(staging.name + suffix).unlink(missing_ok=True)


def _inspect_existing(target: Path) -> SchemaInspection:
    return inspect_database(
        target,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=BASELINE_VERSION,
    )


def _reject_or_return_existing(target: Path) -> bool:
    """Return True when ``target`` is an intact, verified v1 database."""
    if not target.exists():
        return False
    inspection = _inspect_existing(target)
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise BaselineError(
            inspection.state,
            f"目标已存在且不是可校验的 v1 数据库，拒绝覆盖：{inspection.detail}",
        )
    connection = _open_read_only(target)
    try:
        verify_v1_schema(connection)
    except BaselineError as error:
        raise BaselineError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            f"目标已存在但 v1 结构不完整，拒绝覆盖且不补列：{error.detail}",
        ) from error
    finally:
        connection.close()
    return True


def _same_path(first: Path, second: Path) -> bool:
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return False


def _build_into_target(target: Path, app_version: str) -> None:
    staging = _staging_path(target)
    try:
        _build_staging(staging, app_version)
        _verify_staging(staging)
        _publish(staging, target)
    finally:
        _cleanup(staging)


def _guarded_runtime_path(value: str | Path, message: str) -> Path:
    try:
        return external_runtime_path(value)
    except ValueError as error:
        raise BaselineError(StorageState.UNKNOWN, message) from error


def _acquire_initialization_lock(
    target: Path, lock_path: str | Path | None, timeout: float
) -> HeldLock | None:
    if lock_path is None:
        return None
    lock_target = _guarded_runtime_path(lock_path, "迁移锁路径必须位于源码树之外，拒绝写入")
    if _same_path(target, lock_target):
        raise BaselineError(StorageState.UNKNOWN, "迁移锁文件不能与数据库文件同址")
    try:
        return acquire_persistent_lock(lock_target, timeout)
    except LockBusy as error:
        raise BaselineError(StorageState.UNKNOWN, "另一个初始化进程持有迁移锁") from error
    except (LockUnavailable, OSError) as error:
        raise BaselineError(StorageState.UNKNOWN, f"无法获取初始化锁：{error}") from error


def create_v1_database(
    path: str | Path,
    *,
    app_version: str | None = None,
    lock_path: str | Path | None = None,
    lock_timeout: float = 30.0,
) -> Path:
    """Create a verified storage v1 database at a path that must not exist.

    A missing target is built in a private staging file, verified read-only and
    published atomically without overwriting anything. An existing verified v1
    database is returned unchanged. Any other existing file is refused.
    """
    target = _guarded_runtime_path(path, "数据库目标必须位于源码树之外，拒绝写入")
    resolved_app_version = app_version or get_runtime_version()
    if not target.parent.is_dir():
        raise BaselineError(StorageState.UNKNOWN, "目标目录不存在，不自动创建")
    if _reject_or_return_existing(target):
        return target

    lock = _acquire_initialization_lock(target, lock_path, lock_timeout)
    try:
        if _reject_or_return_existing(target):
            return target
        try:
            _build_into_target(target, resolved_app_version)
        except FileExistsError as error:
            raise BaselineError(
                StorageState.UNKNOWN, "目标在初始化期间被其他进程创建，拒绝覆盖"
            ) from error
        return target
    finally:
        if lock is not None:
            lock.release()
