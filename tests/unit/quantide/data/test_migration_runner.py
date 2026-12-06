"""Read-only migration planning and one-transaction-per-step execution."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from filelock import FileLock

from quantide.data.schema_guard import StorageState
from quantide.migrations import (
    Migration,
    MigrationContext,
    MigrationError,
    MigrationRegistry,
    RunnerState,
    apply_migrations,
    plan_migrations,
)

CHECKSUM_V1 = "sha256:" + "1" * 64
CHECKSUM_V2 = "sha256:" + "2" * 64
V1_ROWS = (("acc-1", "Alice", 10_000), ("acc-2", "Bob", 25_000))
V1_ORDERS = (
    ("o-1", "acc-1", "000001.SZ", 100, 1_050, "new"),
    ("o-2", "acc-1", "600000.SH", 200, 880, "filled"),
    ("o-3", "acc-2", "000002.SZ", 50, 1_500, "filled"),
)
EXPECTED_ACCOUNTS = (("acc-1", "Alice", 10_000), ("acc-2", "Bob", 25_000))
EXPECTED_ORDERS = (
    ("o-1", 0, 105_000),
    ("o-2", 1, 176_000),
    ("o-3", 1, 75_000),
)


def _noop(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del connection, context


def _v1_migration(*, checksum: str = CHECKSUM_V1, name: str = "v1_baseline") -> Migration:
    return Migration(1, name, checksum, _noop, _noop)


def _apply_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    connection.execute("ALTER TABLE accounts RENAME COLUMN display_name TO label")
    connection.execute("ALTER TABLE orders ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1")
    connection.execute(
        "UPDATE orders SET status_code = CASE status "
        "WHEN 'new' THEN 0 WHEN 'filled' THEN 1 ELSE -1 END"
    )
    connection.execute("ALTER TABLE orders ADD COLUMN gross_cents INTEGER NOT NULL DEFAULT 0")
    connection.execute("UPDATE orders SET gross_cents = quantity * unit_price_cents")
    connection.execute("CREATE INDEX idx_orders_status_code ON orders(status_code)")


def _verify_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    account_columns = {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}
    if account_columns != {"id", "label", "balance_cents"}:
        raise AssertionError(f"unexpected account columns: {account_columns}")
    if connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] != 3:
        raise AssertionError("order count changed")
    if connection.execute("SELECT COUNT(*) FROM orders WHERE status_code = -1").fetchone()[0] != 0:
        raise AssertionError("unmapped order status")
    if (
        connection.execute(
            "SELECT COUNT(*) FROM orders WHERE gross_cents != quantity * unit_price_cents"
        ).fetchone()[0]
        != 0
    ):
        raise AssertionError("gross amount mismatch")
    if (
        connection.execute("SELECT COUNT(*) FROM accounts WHERE trim(label) = ''").fetchone()[0]
        != 0
    ):
        raise AssertionError("blank account label")


def _apply_v2_then_fail(connection: sqlite3.Connection, context: MigrationContext) -> None:
    _apply_v2(connection, context)
    raise RuntimeError("simulated apply failure after writes")


def _apply_v2_then_commit(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    connection.execute("ALTER TABLE orders ADD COLUMN leaked INTEGER NOT NULL DEFAULT 0")
    connection.commit()
    connection.execute("UPDATE orders SET leaked = 1")


def _apply_v2_then_script(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    connection.execute("ALTER TABLE orders ADD COLUMN leaked INTEGER NOT NULL DEFAULT 0")
    connection.executescript("UPDATE orders SET leaked = 1;")


def _verify_v2_then_fail(connection: sqlite3.Connection, context: MigrationContext) -> None:
    _verify_v2(connection, context)
    raise RuntimeError("simulated verify failure")


def _verify_v2_then_write(connection: sqlite3.Connection, context: MigrationContext) -> None:
    _verify_v2(connection, context)
    connection.execute("INSERT INTO accounts (id, label, balance_cents) VALUES ('x', 'x', 0)")


def _apply_v2_with_bad_foreign_key(
    connection: sqlite3.Connection, context: MigrationContext
) -> None:
    _apply_v2(connection, context)
    connection.execute(
        "CREATE TABLE order_notes ("
        "order_id TEXT NOT NULL REFERENCES orders(id), note TEXT NOT NULL)"
    )
    connection.execute("INSERT INTO order_notes (order_id, note) VALUES ('missing-order', 'x')")


def _apply_v2_with_rewritten_checksum(
    connection: sqlite3.Connection, context: MigrationContext
) -> None:
    _apply_v2(connection, context)
    connection.execute("CREATE TABLE change_marker (id INTEGER)")
    connection.set_authorizer(None)
    connection.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 1",
        (CHECKSUM_V2,),
    )


def _apply_v2_with_deleted_history(
    connection: sqlite3.Connection, context: MigrationContext
) -> None:
    _apply_v2(connection, context)
    connection.set_authorizer(None)
    connection.execute("DELETE FROM schema_migrations WHERE version = 1")


def _apply_v2_with_rewritten_audit(
    connection: sqlite3.Connection, context: MigrationContext
) -> None:
    _apply_v2(connection, context)
    connection.set_authorizer(None)
    connection.execute(
        "UPDATE schema_migrations SET applied_at = '1999-01-01T00:00:00+08:00', "
        "app_version = '0.0.0' WHERE version = 1"
    )


def _apply_v2_updating_history_without_bypass(
    connection: sqlite3.Connection, context: MigrationContext
) -> None:
    _apply_v2(connection, context)
    connection.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 1",
        (CHECKSUM_V2,),
    )


def _registry(
    v2_apply=_apply_v2,
    v2_verify=_verify_v2,
    *,
    v1_checksum: str = CHECKSUM_V1,
    v1_name: str = "v1_baseline",
    v2_name: str = "v2_normalize_orders",
) -> MigrationRegistry:
    return MigrationRegistry(
        (
            _v1_migration(checksum=v1_checksum, name=v1_name),
            Migration(2, v2_name, CHECKSUM_V2, v2_apply, v2_verify),
        )
    )


def _create_v1_database(
    path: Path,
    *,
    checksum: str = CHECKSUM_V1,
    name: str = "v1_baseline",
    user_version: int = 1,
) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "checksum TEXT NOT NULL, applied_at TEXT NOT NULL, "
            "app_version TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE accounts ("
            "id TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
            "balance_cents INTEGER NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE orders ("
            "id TEXT PRIMARY KEY, account_id TEXT NOT NULL, symbol TEXT NOT NULL, "
            "quantity INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL, "
            "status TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO accounts (id, display_name, balance_cents) VALUES (?, ?, ?)",
            V1_ROWS,
        )
        connection.executemany(
            "INSERT INTO orders (id, account_id, symbol, quantity, "
            "unit_price_cents, status) VALUES (?, ?, ?, ?, ?, ?)",
            V1_ORDERS,
        )
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (1, ?, ?, '2026-12-03T00:00:00+08:00', '0.6.0')",
            (name, checksum),
        )
        connection.execute(f"PRAGMA user_version = {int(user_version)}")
        connection.commit()
    finally:
        connection.close()


def _snapshot(path: Path) -> tuple[bytes, set[str]]:
    return path.read_bytes(), {item.name for item in path.parent.iterdir()}


def _schema_columns(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    finally:
        connection.close()


def _migration_rows(path: Path) -> list[tuple[int, str, str]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
    finally:
        connection.close()


def _history_rows(path: Path) -> list[tuple[int, str, str, str, str]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT version, name, checksum, applied_at, app_version "
            "FROM schema_migrations ORDER BY version"
        ).fetchall()
    finally:
        connection.close()


def _table_names(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        connection.close()


def _user_version(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def _assert_rolled_back(path: Path) -> None:
    assert _user_version(path) == 1
    assert _history_rows(path) == [
        (1, "v1_baseline", CHECKSUM_V1, "2026-12-03T00:00:00+08:00", "0.6.0")
    ]
    assert "display_name" in _schema_columns(path, "accounts")
    assert "label" not in _schema_columns(path, "accounts")
    assert "status_code" not in _schema_columns(path, "orders")
    assert "gross_cents" not in _schema_columns(path, "orders")
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT id, display_name, balance_cents FROM accounts ORDER BY id"
        ).fetchall() == list(V1_ROWS)
        assert connection.execute(
            "SELECT id, account_id, symbol, quantity, unit_price_cents, status "
            "FROM orders ORDER BY id"
        ).fetchall() == list(V1_ORDERS)
    finally:
        connection.close()


def test_plan_reports_pending_migration_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    before = _snapshot(path)

    plan = plan_migrations(path, registry=_registry())

    assert plan.state is StorageState.MIGRATION_REQUIRED
    assert plan.current_version == 1
    assert plan.target_version == 2
    assert [migration.name for migration in plan.pending] == ["v2_normalize_orders"]
    assert plan.checksums_verified is True
    assert _snapshot(path) == before


def test_plan_is_current_after_a_successful_apply(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    registry = _registry()
    apply_migrations(path, registry=registry, lock_path=tmp_path / "migration.lock")

    plan = plan_migrations(path, registry=registry)

    assert plan.state is StorageState.CURRENT
    assert plan.pending == ()
    assert plan.checksums_verified is True


def test_plan_rejects_a_tampered_checksum(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path, checksum=CHECKSUM_V2)
    before = _snapshot(path)

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=_registry())

    assert caught.value.state is StorageState.CHECKSUM_MISMATCH
    assert _snapshot(path) == before


def test_plan_rejects_a_mismatched_migration_name(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path, name="legacy_v1")

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=_registry())

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "名称" in caught.value.detail


def test_plan_rejects_an_unversioned_legacy_database(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE orders (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO orders VALUES ('o-1')")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(path)

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=_registry())

    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    assert _snapshot(path) == before


def test_plan_rejects_an_empty_database_candidate(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.touch()

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=_registry())

    assert caught.value.state is StorageState.EMPTY
    assert path.read_bytes() == b""


def test_plan_rejects_a_missing_database_without_creating_it(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=_registry())

    assert caught.value.state is StorageState.MISSING
    assert not path.exists()


def test_plan_rejects_a_newer_database(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "checksum TEXT NOT NULL, applied_at TEXT NOT NULL, "
            "app_version TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations VALUES (?, ?, ?, 'now', '0.6.0')",
            (
                (1, "v1_baseline", CHECKSUM_V1),
                (2, "v2_normalize_orders", CHECKSUM_V2),
                (3, "v3_future", "sha256:" + "3" * 64),
            ),
        )
        connection.execute("PRAGMA user_version = 3")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=_registry())

    assert caught.value.state is StorageState.DATABASE_NEWER


def test_plan_rejects_an_empty_registry(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        plan_migrations(path, registry=MigrationRegistry(()))

    assert caught.value.state is StorageState.UNKNOWN
    assert "注册表为空" in caught.value.detail


def test_apply_commits_ddl_backfill_record_and_user_version_together(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    lock = tmp_path / "migration.lock"

    result = apply_migrations(path, registry=_registry(), lock_path=lock)

    assert result.from_version == 1
    assert result.to_version == 2
    assert result.applied == ("v2_normalize_orders",)
    assert result.backup_dir is None
    assert result.duration_ms >= 0
    assert _user_version(path) == 2
    rows = _migration_rows(path)
    assert [(row[0], row[1]) for row in rows] == [
        (1, "v1_baseline"),
        (2, "v2_normalize_orders"),
    ]
    assert rows[1][2] == CHECKSUM_V2
    history = _history_rows(path)
    assert history[0] == (
        1,
        "v1_baseline",
        CHECKSUM_V1,
        "2026-12-03T00:00:00+08:00",
        "0.6.0",
    )
    assert history[1][:3] == (2, "v2_normalize_orders", CHECKSUM_V2)
    assert history[1][3] and history[1][4]
    assert _schema_columns(path, "accounts") == {"id", "label", "balance_cents"}
    assert {"status_code", "gross_cents"}.issubset(_schema_columns(path, "orders"))
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT id, label, balance_cents FROM accounts ORDER BY id"
        ).fetchall() == list(EXPECTED_ACCOUNTS)
        assert connection.execute(
            "SELECT id, status_code, gross_cents FROM orders ORDER BY id"
        ).fetchall() == list(EXPECTED_ORDERS)
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_orders_status_code'"
        ).fetchone() == ("idx_orders_status_code",)
    finally:
        connection.close()


def test_apply_is_idempotent_and_does_not_rewrite_the_database(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    registry = _registry()
    lock = tmp_path / "migration.lock"
    apply_migrations(path, registry=registry, lock_path=lock)
    before = _snapshot(path)

    result = apply_migrations(path, registry=registry, lock_path=lock)

    assert result.from_version == 2
    assert result.to_version == 2
    assert result.applied == ()
    assert _snapshot(path) == before
    assert [row[0] for row in _migration_rows(path)] == [1, 2]


def test_verify_failure_rolls_back_all_four_parts(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_verify=_verify_v2_then_fail),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.version == 2
    assert caught.value.stage == "verify"
    assert caught.value.rolled_back is True
    _assert_rolled_back(path)


def test_apply_failure_after_writes_rolls_back_everything(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_apply=_apply_v2_then_fail),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.version == 2
    assert caught.value.stage == "apply"
    assert caught.value.rolled_back is True
    _assert_rolled_back(path)


def test_verify_cannot_write(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_verify=_verify_v2_then_write),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.stage == "verify"
    assert caught.value.rolled_back is True
    _assert_rolled_back(path)


def test_apply_cannot_commit_implicitly(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_apply=_apply_v2_then_commit),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.stage == "apply"
    assert caught.value.rolled_back is True
    _assert_rolled_back(path)


def test_apply_cannot_run_a_script_that_commits(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_apply=_apply_v2_then_script),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.stage == "apply"
    assert caught.value.rolled_back is True
    _assert_rolled_back(path)


def test_foreign_key_violation_blocks_the_commit(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_apply=_apply_v2_with_bad_foreign_key),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.stage == "foreign_key_check"
    assert caught.value.rolled_back is True
    _assert_rolled_back(path)


def test_apply_rejects_a_tampered_checksum_before_writing(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path, checksum=CHECKSUM_V2)
    before = _snapshot(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(path, registry=_registry(), lock_path=tmp_path / "migration.lock")

    assert caught.value.state is StorageState.CHECKSUM_MISMATCH
    assert _snapshot(path) == before


def test_apply_rejects_an_unversioned_legacy_database(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE orders (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO orders VALUES ('o-1')")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(path, registry=_registry(), lock_path=tmp_path / "migration.lock")

    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    assert _snapshot(path) == before
    assert "status_code" not in _schema_columns(path, "orders")


def test_apply_rejects_an_empty_database_and_keeps_it_empty(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.touch()

    with pytest.raises(MigrationError) as caught:
        apply_migrations(path, registry=_registry(), lock_path=tmp_path / "migration.lock")

    assert caught.value.state is StorageState.EMPTY
    assert path.read_bytes() == b""
    assert sorted(item.name for item in tmp_path.iterdir()) == ["quantide.db"]


def test_apply_reports_locked_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    lock_path = tmp_path / "migration.lock"
    before = path.read_bytes()

    with FileLock(str(lock_path), timeout=0):
        with pytest.raises(MigrationError) as caught:
            apply_migrations(
                path,
                registry=_registry(),
                lock_path=lock_path,
                lock_timeout=0,
            )

    assert caught.value.state is RunnerState.LOCKED
    assert caught.value.stage == "lock"
    assert path.read_bytes() == before
    assert _user_version(path) == 1
    assert [row[0] for row in _migration_rows(path)] == [1]
    assert "status_code" not in _schema_columns(path, "orders")

    result = apply_migrations(path, registry=_registry(), lock_path=lock_path, lock_timeout=0)
    assert result.applied == ("v2_normalize_orders",)
    assert _user_version(path) == 2


def _worker_path() -> Path:
    return Path(__file__).with_name("_migration_worker.py")


def _wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {path.name}")
        time.sleep(0.01)


def _run_worker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_worker_path()), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _assert_no_partial_v2(path: Path, tables_before: set[str]) -> None:
    assert _user_version(path) == 1
    assert [(row[0], row[1]) for row in _migration_rows(path)] == [(1, "v1_baseline")]
    assert _table_names(path) == tables_before
    assert "display_name" in _schema_columns(path, "accounts")
    assert "status_code" not in _schema_columns(path, "orders")


@pytest.mark.parametrize(
    ("apply_step", "expected_stage"),
    [
        (_apply_v2_with_rewritten_checksum, "history_guard"),
        (_apply_v2_with_deleted_history, "history_guard"),
        (_apply_v2_with_rewritten_audit, "history_guard"),
        (_apply_v2_updating_history_without_bypass, "apply"),
    ],
)
def test_rewriting_applied_history_is_rejected_before_commit(
    tmp_path: Path, apply_step, expected_stage: str
) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    tables_before = _table_names(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_apply=apply_step),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.version == 2
    assert caught.value.stage == expected_stage
    assert caught.value.rolled_back is True
    _assert_no_partial_v2(path, tables_before)
    assert "change_marker" not in _table_names(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT id, display_name, balance_cents FROM accounts ORDER BY id"
        ).fetchall() == list(V1_ROWS)
        assert connection.execute(
            "SELECT id, status, quantity, unit_price_cents FROM orders ORDER BY id"
        ).fetchall() == [(row[0], row[5], row[3], row[4]) for row in V1_ORDERS]
    finally:
        connection.close()


def test_rewritten_audit_fields_are_detected_even_when_keys_match(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    baseline = _history_rows(path)

    with pytest.raises(MigrationError) as caught:
        apply_migrations(
            path,
            registry=_registry(v2_apply=_apply_v2_with_rewritten_audit),
            lock_path=tmp_path / "migration.lock",
        )

    assert caught.value.stage == "history_guard"
    assert _history_rows(path) == baseline
    assert baseline[0][3] == "2026-12-03T00:00:00+08:00"
    assert baseline[0][4] == "0.6.0"


def test_lock_path_cannot_be_the_database_file(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    before = path.read_bytes()

    with pytest.raises(MigrationError) as caught:
        apply_migrations(path, registry=_registry(), lock_path=path)

    assert caught.value.state is RunnerState.FAILED
    assert caught.value.stage == "lock"
    assert "同址" in caught.value.detail
    assert path.read_bytes() == before
    assert _user_version(path) == 1


def test_two_real_processes_cannot_hold_the_same_lock(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    lock_path = tmp_path / "migration.lock"
    ready = tmp_path / "holder.ready"
    release = tmp_path / "holder.release"
    before = path.read_bytes()
    holder = subprocess.Popen(
        [sys.executable, str(_worker_path()), "hold", str(lock_path), str(ready), str(release)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(ready)
        contenders = [tmp_path / "contender-1.json", tmp_path / "contender-2.json"]
        processes = [
            subprocess.Popen(
                [
                    sys.executable,
                    str(_worker_path()),
                    "apply",
                    str(path),
                    str(lock_path),
                    str(result),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for result in contenders
        ]
        for process in processes:
            assert process.wait(timeout=120) == 0
        payloads = [json.loads(result.read_text()) for result in contenders]
        for payload in payloads:
            assert payload["state"] == "LOCKED", payloads
            assert payload["stage"] == "lock", payloads
            assert payload["applied"] == [], payloads
        assert path.read_bytes() == before
        assert _user_version(path) == 1
        assert [row[0] for row in _migration_rows(path)] == [1]
        assert "status_code" not in _schema_columns(path, "orders")
    finally:
        release.touch()
        holder.wait(timeout=30)

    result = apply_migrations(path, registry=_registry(), lock_path=lock_path, lock_timeout=0)
    assert result.applied == ("v2_normalize_orders",)
    assert _user_version(path) == 2
    assert [row[0] for row in _migration_rows(path)] == [1, 2]

    second = apply_migrations(path, registry=_registry(), lock_path=lock_path, lock_timeout=0)
    assert second.applied == ()
    assert _user_version(path) == 2
    assert [row[0] for row in _migration_rows(path)] == [1, 2]


def test_concurrent_processes_apply_a_migration_only_once(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    lock_path = tmp_path / "migration.lock"
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    workers = [
        subprocess.Popen(
            [
                sys.executable,
                str(_worker_path()),
                "apply",
                str(path),
                str(lock_path),
                str(result),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for result in (first, second)
    ]
    for worker in workers:
        assert worker.wait(timeout=120) == 0
    payloads = [json.loads(result.read_text()) for result in (first, second)]

    applied = [payload for payload in payloads if payload["state"] == "OK" and payload["applied"]]
    others = [payload for payload in payloads if payload not in applied]
    assert len(applied) == 1, payloads
    assert len(others) == 1, payloads
    assert others[0]["state"] in {"LOCKED", "OK"}, payloads
    if others[0]["state"] == "LOCKED":
        assert others[0]["stage"] == "lock"
    else:
        assert others[0]["applied"] == []
    assert applied[0]["applied"] == ["v2_normalize_orders"]
    assert _user_version(path) == 2
    assert [row[0] for row in _migration_rows(path)] == [1, 2]
    assert _table_names(path).isdisjoint({"change_marker"})


def test_a_later_step_cannot_rewrite_already_committed_history(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_v1_database(path)
    checksum_v3 = "sha256:" + "3" * 64

    def apply_v3(connection: sqlite3.Connection, context: MigrationContext) -> None:
        del context
        connection.execute("CREATE TABLE v3_marker (id INTEGER)")
        connection.set_authorizer(None)
        connection.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = 1",
            (checksum_v3,),
        )

    registry = MigrationRegistry(
        (
            _v1_migration(),
            Migration(2, "v2_normalize_orders", CHECKSUM_V2, _apply_v2, _verify_v2),
            Migration(3, "v3_marker", checksum_v3, apply_v3, _noop),
        )
    )

    with pytest.raises(MigrationError) as caught:
        apply_migrations(path, registry=registry, lock_path=tmp_path / "migration.lock")

    assert caught.value.version == 3
    assert caught.value.stage == "history_guard"
    assert caught.value.rolled_back is True
    assert _user_version(path) == 2
    assert [row[0] for row in _migration_rows(path)] == [1, 2]
    assert _history_rows(path)[0][2] == CHECKSUM_V1
    assert "v3_marker" not in _table_names(path)
    assert "gross_cents" in _schema_columns(path, "orders")
