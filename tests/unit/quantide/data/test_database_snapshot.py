"""Cold SQLite snapshots accept only stopped, verified v1 databases.

Every case uses real SQLite files under pytest's temporary directory. The
snapshot primitive is deliberately narrow: no online/WAL support, no manifest,
no config/data/user-file coverage and no restore claim.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState
from quantide.migrations.backup import (
    DatabaseSnapshot,
    SnapshotError,
    snapshot_stopped_database,
)
from quantide.migrations.baseline import create_v1_database
from scripts.artifact_paths import ROOT

SIDECARS = ("-wal", "-shm", "-journal")


def _source(tmp_path: Path) -> Path:
    directory = tmp_path / "live"
    directory.mkdir()
    database = directory / "quantide.db"
    create_v1_database(database, app_version="0.6.0")
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) "
            "VALUES ('p1', 'AAPL', 1, 10, 'order-1')"
        )
        connection.execute(
            "INSERT INTO trades (portfolio_id, tid, qtoid, asset, shares, price) "
            "VALUES ('p1', 'trade-1', 'order-1', 'AAPL', 10, 12.5)"
        )
    return database


def _directory_state(directory: Path) -> dict[str, bytes | str]:
    state: dict[str, bytes | str] = {}
    for entry in sorted(directory.iterdir()):
        state[entry.name] = entry.read_bytes() if entry.is_file() else "<dir>"
    return state


def _target(tmp_path: Path) -> Path:
    parent = tmp_path / "backup"
    parent.mkdir()
    return parent / "quantide.db"


def test_snapshot_is_readable_and_leaves_the_source_untouched(tmp_path):
    database = _source(tmp_path)
    target = _target(tmp_path)
    source_bytes = database.read_bytes()
    source_directory = _directory_state(database.parent)

    snapshot = snapshot_stopped_database(database, target)

    assert isinstance(snapshot, DatabaseSnapshot)
    assert snapshot.path == target.resolve()
    assert snapshot.bytes == target.stat().st_size
    assert snapshot.sha256 == hashlib.sha256(target.read_bytes()).hexdigest()
    assert snapshot.db_schema == 1
    assert snapshot.tables == (
        "app_state",
        "assets",
        "backtest_logs",
        "data_sync_tasks",
        "orders",
        "portfolios",
        "position_snapshots",
        "positions",
        "schema_migrations",
        "strategy_config",
        "strategy_info",
        "strategy_logs",
        "trades",
    )

    with (
        closing(sqlite3.connect(f"{target.as_uri()}?mode=ro&immutable=1", uri=True)) as connection,
        connection,
    ):
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute(
            "SELECT version, name, checksum FROM schema_migrations"
        ).fetchall() == [
            (
                1,
                "v1_baseline",
                "sha256:21bf0ceb97f6b30490e96e3052440c6e88a692adf7b08bdf27819b7795185bca",
            )
        ]
        assert connection.execute("SELECT runtime_mode FROM app_state WHERE id = 1").fetchone() == (
            "paper",
        )
        assert connection.execute(
            "SELECT portfolio_id, asset, side, shares, qtoid FROM orders"
        ).fetchall() == [("p1", "AAPL", 1, 10.0, "order-1")]
        assert connection.execute(
            "SELECT portfolio_id, tid, qtoid, asset, shares, price FROM trades"
        ).fetchall() == [("p1", "trade-1", "order-1", "AAPL", 10.0, 12.5)]

    assert database.read_bytes() == source_bytes
    assert _directory_state(database.parent) == source_directory
    assert sorted(entry.name for entry in target.parent.iterdir()) == ["quantide.db"]
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_existing_target_is_refused_without_modification(tmp_path):
    database = _source(tmp_path)
    target = _target(tmp_path)
    target.write_bytes(b"existing-user-file")
    before = target.read_bytes()

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, target)

    assert caught.value.stage == "target"
    assert target.read_bytes() == before
    assert str(tmp_path) not in str(caught.value)


def test_target_parent_must_already_exist(tmp_path):
    database = _source(tmp_path)
    target = tmp_path / "missing-parent" / "quantide.db"

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, target)

    assert caught.value.stage == "path"
    assert not target.parent.exists()


def test_source_tree_target_and_symlink_alias_are_refused(tmp_path):
    database = _source(tmp_path)
    direct = ROOT / "snapshot-must-not-exist.db"

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, direct)
    assert caught.value.stage == "path"
    assert not direct.exists()

    alias = tmp_path / "checkout-alias"
    alias.symlink_to(ROOT, target_is_directory=True)
    through_alias = alias / "snapshot-through-alias.db"
    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, through_alias)
    assert caught.value.stage == "path"
    assert not (ROOT / "snapshot-through-alias.db").exists()


def test_source_inside_the_checkout_is_refused(tmp_path):
    target = _target(tmp_path)
    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(ROOT / "quantide.db", target)
    assert caught.value.stage == "path"
    assert not target.exists()


def test_target_may_not_alias_the_source_or_its_sidecars(tmp_path):
    database = _source(tmp_path)
    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, database)
    assert caught.value.stage == "target"

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, database.with_name(database.name + "-wal"))
    assert caught.value.stage == "target"


@pytest.mark.parametrize("suffix", SIDECARS)
def test_any_source_sidecar_is_refused(tmp_path, suffix):
    database = _source(tmp_path)
    database.with_name(database.name + suffix).write_bytes(b"leftover")
    target = _target(tmp_path)

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, target)

    assert caught.value.stage == "source"
    assert not target.exists()


def test_active_write_transaction_is_refused_by_its_journal(tmp_path):
    database = _source(tmp_path)
    target = _target(tmp_path)
    writer = sqlite3.connect(database)
    writer.execute("BEGIN EXCLUSIVE")
    writer.execute("INSERT INTO app_state (id, runtime_mode) VALUES (2, 'locked')")
    try:
        assert database.with_name(database.name + "-journal").is_file()
        with pytest.raises(SnapshotError) as caught:
            snapshot_stopped_database(database, target)
    finally:
        writer.rollback()
        writer.close()

    assert caught.value.stage == "source"
    assert not target.exists()


def test_symlinked_source_alias_is_refused(tmp_path):
    database = _source(tmp_path)
    alias = tmp_path / "alias.db"
    alias.symlink_to(database)
    target = _target(tmp_path)

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(alias, target)

    assert caught.value.stage == "source"
    assert not target.exists()


def test_unversioned_source_is_refused(tmp_path):
    database = tmp_path / "legacy.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE old_orders (id INTEGER PRIMARY KEY)")
    target = _target(tmp_path)

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, target)

    assert caught.value.stage == "source"
    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    assert not target.exists()


def test_empty_or_missing_source_is_refused(tmp_path):
    target = _target(tmp_path)
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(empty, target)
    assert caught.value.stage == "source"
    assert caught.value.state is StorageState.EMPTY

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(tmp_path / "missing.db", target)
    assert caught.value.stage == "source"
    assert caught.value.state is StorageState.MISSING


def test_injected_snapshot_failure_leaves_no_target_or_foreign_files(tmp_path, monkeypatch):
    database = _source(tmp_path)
    target = _target(tmp_path)
    foreign = target.parent / "someone-else.txt"
    foreign.write_text("keep", encoding="utf-8")
    import quantide.migrations.backup as backup_module

    def fail(*args, **kwargs):
        del args, kwargs
        raise sqlite3.OperationalError("SECRET /private/path")

    monkeypatch.setattr(backup_module, "_copy_snapshot", fail)

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, target)

    assert caught.value.stage == "snapshot"
    assert "SECRET" not in str(caught.value)
    assert str(tmp_path) not in str(caught.value)
    assert not target.exists()
    assert foreign.read_text(encoding="utf-8") == "keep"
    assert sorted(entry.name for entry in target.parent.iterdir()) == ["someone-else.txt"]


def test_injected_publish_failure_leaves_no_target_or_staging(tmp_path, monkeypatch):
    database = _source(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.backup as backup_module

    def fail(staging, destination):
        del staging, destination
        raise SnapshotError(StorageState.UNKNOWN, "injected publish failure", stage="publish")

    monkeypatch.setattr(backup_module, "_publish", fail)

    with pytest.raises(SnapshotError) as caught:
        snapshot_stopped_database(database, target)

    assert caught.value.stage == "publish"
    assert not target.exists()
    assert list(target.parent.iterdir()) == []


def test_user_tables_excludes_sqlite_internal_names_but_keeps_sqlite_prefixed_user_tables(
    tmp_path,
):
    database = _source(tmp_path)
    target = _target(tmp_path)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE sqliteX (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE counter (id INTEGER PRIMARY KEY AUTOINCREMENT)")

    snapshot = snapshot_stopped_database(database, target)

    assert "sqliteX" in snapshot.tables
    assert "counter" in snapshot.tables
    assert "sqlite_sequence" not in snapshot.tables
