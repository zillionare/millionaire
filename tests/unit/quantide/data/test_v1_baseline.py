"""A fresh install builds a verified storage v1 database and never adopts old files."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState, inspect_database
from quantide.data.sqlite import SQLiteDB
from quantide.migrations import (
    BASELINE_CHECKSUM,
    BASELINE_NAME,
    BASELINE_SQL,
    BASELINE_STATEMENTS,
    BASELINE_TABLES,
    PRODUCTION_REGISTRY,
    BaselineError,
    Migration,
    MigrationContext,
    MigrationRegistry,
    compute_checksum,
    create_v1_database,
)

PINNED_BASELINE_CHECKSUM = "sha256:21bf0ceb97f6b30490e96e3052440c6e88a692adf7b08bdf27819b7795185bca"
TEST_CHECKSUM_V2 = "sha256:" + "2" * 64

EXPECTED_TABLES = frozenset(
    {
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
    }
)

EXPECTED_INDEXES = frozenset(
    {
        "idx_assets_portfolio_id_dt",
        "idx_backtest_logs_portfolio_id_dt",
        "idx_data_sync_tasks_status",
        "idx_orders_qtoid_tm",
        "idx_portfolios_portfolio_id",
        "idx_positions_portfolio_id_asset_dt",
        "idx_strategy_config_key",
        "idx_strategy_info_name",
        "idx_strategy_logs_portfolio_id_dt_key",
        "idx_trades_qtoid",
        "idx_trades_tid_tm",
    }
)


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def _table_names(path: Path) -> set[str]:
    with _connect(path) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }


def _index_names(path: Path) -> set[str]:
    with _connect(path) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
            )
        }


def _user_version(path: Path) -> int:
    with _connect(path) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _history(path: Path) -> list[tuple[int, str, str, str, str]]:
    with _connect(path) as connection:
        return connection.execute(
            "SELECT version, name, checksum, applied_at, app_version "
            "FROM schema_migrations ORDER BY version"
        ).fetchall()


def _schema(path: Path) -> dict[str, str]:
    with _connect(path) as connection:
        return {
            row[0]: row[1] or ""
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }


def _files(tmp_path: Path) -> list[str]:
    return sorted(item.name for item in tmp_path.iterdir())


def test_production_registry_holds_only_the_real_v1_baseline() -> None:
    assert len(PRODUCTION_REGISTRY.migrations) == 1
    migration = PRODUCTION_REGISTRY.migrations[0]
    assert migration.version == 1
    assert migration.name == BASELINE_NAME == "v1_baseline"
    assert migration.checksum == BASELINE_CHECKSUM
    assert PRODUCTION_REGISTRY.expected_checksums() == {1: BASELINE_CHECKSUM}


def test_baseline_checksum_is_frozen_and_derived_from_the_sql() -> None:
    assert BASELINE_CHECKSUM == compute_checksum(BASELINE_SQL)
    assert BASELINE_CHECKSUM == PINNED_BASELINE_CHECKSUM
    assert BASELINE_CHECKSUM != compute_checksum(BASELINE_SQL + " ")
    assert len(BASELINE_STATEMENTS) == len(BASELINE_TABLES) + len(EXPECTED_INDEXES)


def test_create_v1_database_builds_a_complete_verified_schema(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"

    created = create_v1_database(path, app_version="0.6.0")

    assert created == path
    assert _table_names(path) == EXPECTED_TABLES
    assert _index_names(path) == EXPECTED_INDEXES
    assert _user_version(path) == 1
    history = _history(path)
    assert len(history) == 1
    assert history[0][0:3] == (1, BASELINE_NAME, BASELINE_CHECKSUM)
    assert history[0][3]
    assert history[0][4] == "0.6.0"

    inspection = inspect_database(
        path,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=1,
    )
    assert inspection.state is StorageState.CURRENT
    assert inspection.checksums_verified is True
    assert inspection.migration_version == 1


def test_create_v1_database_enforces_core_constraints(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)

    with _connect(path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "INSERT INTO orders (qtoid, tm) VALUES ('qtoid-1', '2026-12-03T09:30:00')"
        )
        connection.execute(
            "INSERT INTO trades (tid, qtoid, tm) VALUES ('tid-1', 'qtoid-1', '2026-12-03T09:31:00')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO orders (qtoid, tm) VALUES ('qtoid-1', '2026-12-03T09:32:00')"
            )
        connection.execute(
            "INSERT INTO positions (portfolio_id, dt, asset) "
            "VALUES ('p-1', '2026-12-03', '000001.SZ')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO positions (portfolio_id, dt, asset) "
                "VALUES ('p-1', '2026-12-03', '000001.SZ')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO trades (tid, qtoid, tm) "
                "VALUES ('tid-2', 'missing-order', '2026-12-03T09:33:00')"
            )
        connection.rollback()

    with _connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_create_v1_database_is_idempotent_and_does_not_rewrite(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path, app_version="0.6.0")
    before = path.read_bytes()
    before_history = _history(path)

    again = create_v1_database(path, app_version="9.9.9")

    assert again == path
    assert path.read_bytes() == before
    assert _history(path) == before_history
    assert len(_history(path)) == 1
    assert _files(tmp_path) == ["quantide.db"]


def test_create_v1_database_refuses_an_unversioned_nonempty_database(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    with _connect(path) as connection:
        connection.execute("CREATE TABLE legacy_orders (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO legacy_orders VALUES ('o-1')")
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    assert path.read_bytes() == before
    assert _table_names(path) == {"legacy_orders"}


def test_create_v1_database_refuses_a_zero_byte_file_without_overwriting(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    path.touch()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.EMPTY
    assert path.read_bytes() == b""
    assert _files(tmp_path) == ["quantide.db"]


def test_create_v1_database_refuses_a_newer_database(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    with _connect(path) as connection:
        connection.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "checksum TEXT NOT NULL, applied_at TEXT NOT NULL, "
            "app_version TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations VALUES "
            "(1, 'v1_baseline', ?, 'now', '0.6.0'), "
            "(2, 'v2_future', ?, 'now', '9.9.9')",
            (BASELINE_CHECKSUM, TEST_CHECKSUM_V2),
        )
        connection.execute("PRAGMA user_version = 2")
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.DATABASE_NEWER
    assert path.read_bytes() == before


def test_create_v1_database_refuses_a_checksum_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = 1",
            (TEST_CHECKSUM_V2,),
        )
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.CHECKSUM_MISMATCH
    assert path.read_bytes() == before


def test_create_v1_database_leaves_no_partial_database_on_build_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "quantide.db"

    def fail_verify(staging: Path) -> None:
        raise RuntimeError("simulated verification failure")

    monkeypatch.setattr("quantide.migrations.baseline._verify_staging", fail_verify)

    with pytest.raises(RuntimeError):
        create_v1_database(path)

    assert not path.exists()
    assert _files(tmp_path) == []


def test_create_v1_database_leaves_no_partial_database_on_midway_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "quantide.db"
    broken = (*BASELINE_STATEMENTS[:5], "CREATE TABLE broken (", *BASELINE_STATEMENTS[5:])
    monkeypatch.setattr("quantide.migrations.baseline.BASELINE_STATEMENTS", broken)

    with pytest.raises(sqlite3.OperationalError):
        create_v1_database(path)

    assert not path.exists()
    assert _files(tmp_path) == []


def test_create_v1_database_refuses_to_overwrite_a_concurrently_created_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.baseline as baseline

    path = tmp_path / "quantide.db"
    original_verify = baseline._verify_staging

    def rival_appears_after_verification(staging: Path) -> None:
        original_verify(staging)
        with sqlite3.connect(path) as rival:
            rival.execute("CREATE TABLE rival (id INTEGER)")
            rival.execute("INSERT INTO rival VALUES (1)")

    monkeypatch.setattr(baseline, "_verify_staging", rival_appears_after_verification)

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert "拒绝覆盖" in caught.value.detail
    assert _table_names(path) == {"rival"}
    assert _files(tmp_path) == ["quantide.db"]


def test_create_v1_database_refuses_a_lock_path_at_the_database(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path, lock_path=path)

    assert "同址" in caught.value.detail
    assert not path.exists()
    assert _files(tmp_path) == []


def test_create_v1_database_with_lock_keeps_the_lock_outside_the_result(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    lock = tmp_path / "migration.lock"

    create_v1_database(path, lock_path=lock)

    assert _table_names(path) == EXPECTED_TABLES
    names = sorted(item.name for item in tmp_path.iterdir())
    if os.name == "nt":
        assert [name for name in names if name != "migration.lock"] == ["quantide.db"]
    else:
        assert names == ["migration.lock", "quantide.db"]


def test_create_v1_database_rejects_a_missing_parent_directory(
    tmp_path: Path,
) -> None:
    path = tmp_path / "missing" / "quantide.db"

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert "目录不存在" in caught.value.detail
    assert not path.exists()
    assert not path.parent.exists()


def test_v1_schema_matches_sqlite_utils_initialization_structurally(
    tmp_path: Path,
) -> None:
    built = tmp_path / "built.db"
    create_v1_database(built)
    reference = tmp_path / "reference.db"
    database = SQLiteDB()
    try:
        database.init(reference)
    finally:
        database.close()

    built_schema = _schema(built)
    reference_schema = _schema(reference)
    reference_tables = {name for name in reference_schema if name in EXPECTED_TABLES}
    assert reference_tables == EXPECTED_TABLES - {"schema_migrations"}
    for table in reference_tables:
        assert _normalized(built_schema[table]) == _normalized(reference_schema[table])

    built_indexes = _index_names(built)
    reference_indexes = _index_names(reference) & EXPECTED_INDEXES
    assert reference_indexes == EXPECTED_INDEXES
    assert built_indexes == EXPECTED_INDEXES

    for table in EXPECTED_TABLES - {"schema_migrations"}:
        assert _columns(built, table) == _columns(reference, table)
        assert _foreign_keys(built, table) == _foreign_keys(reference, table)


def _normalized(sql: str) -> str:
    return " ".join(sql.replace("[", "").replace("]", "").replace('"', "").split()).lower()


def _columns(path: Path, table: str) -> list[tuple[str, str, int, str | None, int]]:
    with _connect(path) as connection:
        return [
            (row[1], (row[2] or "").upper(), row[3], row[4], row[5])
            for row in connection.execute(f"PRAGMA table_info({table})")
        ]


def _foreign_keys(path: Path, table: str) -> list[tuple[str, str, str]]:
    with _connect(path) as connection:
        return sorted(
            (row[3], row[2], row[4])
            for row in connection.execute(f"PRAGMA foreign_key_list({table})")
        )


def test_test_only_v1_to_v2_upgrade_still_works_on_a_built_database(
    tmp_path: Path,
) -> None:
    from quantide.migrations import apply_migrations, plan_migrations

    path = tmp_path / "quantide.db"
    create_v1_database(path)
    checksum_v2 = "sha256:" + "3" * 64

    def apply_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
        del context
        connection.execute("CREATE TABLE v2_marker (id INTEGER)")

    registry = MigrationRegistry(
        (
            PRODUCTION_REGISTRY.migrations[0],
            Migration(2, "v2_marker", checksum_v2, apply_v2, lambda c, x: None),
        )
    )

    plan = plan_migrations(path, registry=registry)
    assert plan.state is StorageState.MIGRATION_REQUIRED
    assert plan.checksums_verified is True
    result = apply_migrations(path, registry=registry, lock_path=tmp_path / "m.lock")

    assert result.applied == ("v2_marker",)
    assert _user_version(path) == 2
    assert "v2_marker" in _table_names(path)


def _build_statements_without(table: str) -> tuple[str, ...]:
    return tuple(
        statement
        for statement in BASELINE_STATEMENTS
        if f"CREATE TABLE {table} " not in statement and f"ON {table}(" not in statement
    )


def test_existing_v1_with_a_dropped_business_table_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.execute("DROP TABLE orders")
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "orders" in caught.value.detail
    assert path.read_bytes() == before
    assert "orders" not in _table_names(path)


@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE orders ADD COLUMN broken INTEGER",
        "ALTER TABLE positions ADD COLUMN broken INTEGER",
        "CREATE TABLE extra_facts (id INTEGER PRIMARY KEY, note TEXT)",
        "CREATE TABLE extra_facts (id INTEGER PRIMARY KEY, note TEXT); "
        "CREATE INDEX idx_extra_facts_note ON extra_facts(note)",
    ],
)
def test_existing_v1_tolerates_fact_data_and_non_conflicting_objects(
    tmp_path: Path, damage: str
) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.execute(
            "INSERT INTO portfolios (portfolio_id, kind, start) VALUES ('p-1', 0, '2026-01-01')"
        )
        connection.execute(
            "INSERT INTO orders (qtoid, tm, portfolio_id) "
            "VALUES ('qtoid-1', '2026-12-03T09:30:00', 'p-1')"
        )
        connection.executescript(damage)
    before = path.read_bytes()

    assert create_v1_database(path) == path
    assert path.read_bytes() == before
    assert "qtoid-1" in {row[0] for row in _connect(path).execute("SELECT qtoid FROM orders")}


@pytest.mark.parametrize(
    ("damage", "needle"),
    [
        ("ALTER TABLE orders RENAME COLUMN asset TO asset_code", "orders.asset"),
        ("DROP INDEX idx_orders_qtoid_tm", "idx_orders_qtoid_tm"),
        (
            "CREATE TABLE orders_new (qtoid TEXT PRIMARY KEY)",
            "orders",
        ),
    ],
)
def test_existing_v1_with_damaged_structure_is_refused(
    tmp_path: Path, damage: str, needle: str
) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        if damage.startswith("CREATE TABLE orders_new"):
            connection.execute("DROP TABLE orders")
            connection.execute(damage)
        else:
            connection.execute(damage)
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert needle in caught.value.detail
    assert path.read_bytes() == before


def test_existing_v1_with_extra_migration_row_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.execute(
            "INSERT INTO schema_migrations VALUES (2, 'v2_unregistered', ?, 'now', '0.6.0')",
            (TEST_CHECKSUM_V2,),
        )
        connection.execute("PRAGMA user_version = 2")
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state in {
        StorageState.DATABASE_NEWER,
        StorageState.VERSION_TABLE_INCONSISTENT,
    }
    assert path.read_bytes() == before


def test_existing_v1_with_wrong_user_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.execute("PRAGMA user_version = 0")
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert path.read_bytes() == before


def test_staging_verification_refuses_a_missing_business_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.baseline as baseline

    path = tmp_path / "quantide.db"
    monkeypatch.setattr(baseline, "BASELINE_STATEMENTS", _build_statements_without("orders"))

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "orders" in caught.value.detail
    assert not path.exists()
    assert _files(tmp_path) == []


def test_staging_verification_refuses_a_missing_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.baseline as baseline

    path = tmp_path / "quantide.db"
    monkeypatch.setattr(
        baseline,
        "BASELINE_STATEMENTS",
        tuple(
            statement for statement in BASELINE_STATEMENTS if "idx_orders_qtoid_tm" not in statement
        ),
    )

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "idx_orders_qtoid_tm" in caught.value.detail
    assert not path.exists()
    assert _files(tmp_path) == []


def test_publish_refuses_when_hard_links_are_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    import quantide.migrations.baseline as baseline

    path = tmp_path / "quantide.db"

    def unavailable(source, destination):
        raise OSError(errno.ENOTSUP, "hard links unavailable")

    monkeypatch.setattr(baseline.os, "link", unavailable)

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.UNKNOWN
    assert "原子" in caught.value.detail
    assert not path.exists()
    assert _files(tmp_path) == []


def test_publish_refuses_when_a_rival_file_appears_at_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    import quantide.migrations.baseline as baseline

    path = tmp_path / "quantide.db"
    rival_bytes = b"rival-owned-bytes"

    def unavailable_with_rival(source, destination):
        Path(destination).write_bytes(rival_bytes)
        raise OSError(errno.ENOTSUP, "hard links unavailable")

    monkeypatch.setattr(baseline.os, "link", unavailable_with_rival)

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.UNKNOWN
    assert path.read_bytes() == rival_bytes
    assert _files(tmp_path) == ["quantide.db"]


def test_publish_does_not_delete_a_rival_file_on_link_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.baseline as baseline

    path = tmp_path / "quantide.db"
    rival_bytes = b"rival-owned-bytes"

    def file_exists(source, destination):
        Path(destination).write_bytes(rival_bytes)
        raise FileExistsError(17, "file exists", destination)

    monkeypatch.setattr(baseline.os, "link", file_exists)

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert "拒绝覆盖" in caught.value.detail
    assert path.read_bytes() == rival_bytes
    assert _files(tmp_path) == ["quantide.db"]


def test_baseline_version_identity_is_independent_of_the_global_schema_version() -> None:
    from quantide.migrations import baseline

    assert baseline.BASELINE_VERSION == 1
    assert baseline.PRODUCTION_REGISTRY.migrations[0].version == 1
    assert "DB_SCHEMA_VERSION" not in vars(baseline)


def test_existing_v1_with_a_partial_unique_index_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.executescript(
            "DROP INDEX idx_assets_portfolio_id_dt;"
            "CREATE UNIQUE INDEX idx_assets_portfolio_id_dt "
            "ON assets(portfolio_id, dt) WHERE portfolio_id IS NULL;"
        )
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "idx_assets_portfolio_id_dt" in caught.value.detail
    assert path.read_bytes() == before
    with _connect(path) as connection:
        sql = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_assets_portfolio_id_dt'"
        ).fetchone()[0]
    assert "WHERE" in sql.upper()


def test_existing_v1_with_a_reindexed_table_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.executescript(
            "DROP INDEX idx_assets_portfolio_id_dt;"
            "CREATE UNIQUE INDEX idx_assets_portfolio_id_dt "
            "ON positions(portfolio_id, dt);"
        )
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "idx_assets_portfolio_id_dt" in caught.value.detail
    assert path.read_bytes() == before


def test_existing_v1_with_reordered_or_recollated_index_is_refused(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.executescript(
            "DROP INDEX idx_trades_tid_tm;"
            "CREATE UNIQUE INDEX idx_trades_tid_tm "
            "ON trades(tid COLLATE NOCASE, tm DESC);"
        )
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "idx_trades_tid_tm" in caught.value.detail
    assert path.read_bytes() == before


def test_existing_v1_with_cascading_foreign_key_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    create_v1_database(path)
    with _connect(path) as connection:
        connection.executescript(
            "CREATE TABLE trades_new ("
            "portfolio_id TEXT, tid TEXT PRIMARY KEY, "
            "qtoid TEXT REFERENCES orders(qtoid) ON DELETE CASCADE, "
            "foid TEXT, asset TEXT, shares FLOAT, price FLOAT, amount FLOAT, "
            "tm TEXT, side INTEGER, cid TEXT, fee FLOAT);"
            "INSERT INTO trades_new SELECT * FROM trades;"
            "DROP TABLE trades;"
            "ALTER TABLE trades_new RENAME TO trades;"
            "CREATE INDEX idx_trades_qtoid ON trades(qtoid);"
            "CREATE UNIQUE INDEX idx_trades_tid_tm ON trades(tid, tm);"
        )
    before = path.read_bytes()

    with pytest.raises(BaselineError) as caught:
        create_v1_database(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "外键" in caught.value.detail
    assert path.read_bytes() == before
