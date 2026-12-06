"""Real ``migrate apply`` write: one success and the refusal/rollback cases.

Every case starts from a copy of the frozen v0.6 v1 baseline (its
``expected.json`` is only an oracle and is never copied into the profile), then
uses a test-side ``v1 -> v2`` registry passed through the same production apply
handler. The backup is a real candidate bundle produced by the trusted writer;
eligibility is re-derived from bytes, not from a version, path or flag.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from filelock import FileLock

from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
from quantide.migrations.backup_bundle import create_profile_bundle
from quantide.migrations.backup_eligibility import (
    BackupEligibilityError,
    verify_migration_backup,
)
from quantide.migrations.baseline import BASELINE_CHECKSUM
from quantide.service.migrate_apply import ApplyRefused, apply_pending_migrations

FIXTURE = Path(__file__).resolve().parents[3] / "assets" / "upgrade" / "v06_v1_baseline"
V2_NAME = "v2_normalize_review_ledger"
V2_CHECKSUM = compute_checksum("test-only-v2-nonadditive")


def _copy_profile(root: Path, name: str = "profile") -> Path:
    target = root / name
    shutil.copytree(FIXTURE, target, ignore=shutil.ignore_patterns("expected.json"))
    return target


def _apply_v2(connection: sqlite3.Connection, context: object) -> None:
    del context
    connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
    connection.execute(
        "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
    )
    connection.execute(
        "UPDATE review_ledger SET status_code = CASE status "
        "WHEN 'new' THEN 0 WHEN 'filled' THEN 1 ELSE -1 END"
    )


def _verify_v2(connection: sqlite3.Connection, context: object) -> None:
    del context
    unmapped = connection.execute(
        "SELECT COUNT(*) FROM review_ledger WHERE status_code = -1"
    ).fetchone()[0]
    if unmapped:
        raise AssertionError("unmapped ledger status")


def _registry(verify=_verify_v2, apply=_apply_v2):
    return PRODUCTION_REGISTRY.with_migration(Migration(2, V2_NAME, V2_CHECKSUM, apply, verify))


def _snapshot(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for item in sorted(root.rglob("*")):
        if not item.is_file():
            continue
        key = item.relative_to(root).as_posix()
        try:
            snapshot[key] = item.read_bytes()
        except PermissionError:
            if os.name != "nt":
                raise
            info = item.stat()
            snapshot[key] = f"<locked:{info.st_size}:{info.st_mtime_ns}>".encode()
    return snapshot


def _ledger(path: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(path)) as connection, connection:
        return connection.execute(
            "SELECT id, label, quantity, unit_price_cents, status, status_code "
            "FROM review_ledger ORDER BY id"
        ).fetchall()


def _user_version(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection, connection:
        return connection.execute("PRAGMA user_version").fetchone()[0]


def _history(path: Path) -> list[tuple[int, str]]:
    with closing(sqlite3.connect(path)) as connection, connection:
        return connection.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()


def _bundle(profile: Path, destination: Path):
    return create_profile_bundle(profile, profile, destination)


def test_eligible_backup_applies_v2_and_reports_migrated(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    manifest = _bundle(profile, bundle)
    bundle_bytes = _snapshot(bundle)

    outcome = apply_pending_migrations(
        config_home=profile,
        data_home=profile,
        database=database,
        backup_dir=bundle,
        registry=_registry(),
        app_version="0.6.0",
    )

    assert outcome.from_version == 1
    assert outcome.to_version == 2
    assert outcome.applied == (V2_NAME,)
    assert outcome.source_modified is True
    assert outcome.backup is not None
    assert outcome.backup.roles == ("database", "config_manifest", "data_manifest")
    assert outcome.backup.db_schema == manifest.versions["db_schema"]
    assert _user_version(database) == 2
    assert _history(database) == [(1, "v1_baseline"), (2, V2_NAME)]
    assert _ledger(database) == [
        ("acc-1", "Alice", 100, 1050, "new", 0),
        ("acc-2", "Bob", 200, 880, "filled", 1),
        ("acc-3", "Carol", 50, 1500, "filled", 1),
    ]
    # The pre-migration backup is never rewritten by the write.
    assert _snapshot(bundle) == bundle_bytes


def test_missing_bundle_is_refused_without_touching_the_source(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=tmp_path / "absent",
            registry=_registry(),
        )

    assert caught.value.code == "BUNDLE_NOT_FOUND"
    assert caught.value.exit_code == 2
    assert _snapshot(profile) == before
    assert _user_version(database) == 1


def test_backup_from_another_profile_is_refused(tmp_path: Path) -> None:
    from quantide.migrations import initialize_v1_profile

    source = _copy_profile(tmp_path, "source")
    other = tmp_path / "other"
    other.mkdir()
    initialize_v1_profile(other, data_home=other, app_version="0.6.0")
    bundle = tmp_path / "bundle"
    _bundle(other, bundle)
    before = _snapshot(source)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=source,
            data_home=source,
            database=source / "quantide.db",
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_PROFILE_MISMATCH"
    assert caught.value.exit_code == 4
    assert _snapshot(source) == before
    assert _user_version(source / "quantide.db") == 1


def test_backup_from_stale_business_state_is_refused(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    # A business change after the backup means the bundle no longer matches the
    # current pre-migration state, even though the profile and schema do.
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) "
            "VALUES ('review-acct', '000002.SZ', 1, 10.0, 'late')"
        )
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SOURCE_MISMATCH"
    assert caught.value.exit_code == 4
    assert _snapshot(profile) == before
    assert _user_version(database) == 1


def test_tampered_bundle_is_refused(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    target = bundle / "profile_core" / "config" / "config_manifest.json"
    target.write_bytes(target.read_bytes() + b"\n")
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=profile / "quantide.db",
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_INVALID"
    assert caught.value.exit_code == 4
    assert _snapshot(profile) == before


def test_held_migration_lock_is_refused(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    lock = profile / "quantide.migrate.lock"
    lock.write_bytes(b"")

    with FileLock(str(lock), timeout=0):
        before = _snapshot(profile)
        with pytest.raises(ApplyRefused) as caught:
            apply_pending_migrations(
                config_home=profile,
                data_home=profile,
                database=database,
                backup_dir=bundle,
                registry=_registry(),
            )
        assert _snapshot(profile) == before

    assert caught.value.code == "LOCKED"
    assert caught.value.exit_code == 5
    assert _user_version(database) == 1


def test_verify_failure_rolls_back_and_keeps_v1(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    oracle = json.loads((FIXTURE / "expected.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(database)) as connection, connection:
        before_rows = connection.execute(
            "SELECT id, display_name, quantity, unit_price_cents, status "
            "FROM review_ledger ORDER BY id"
        ).fetchall()

    def failing_verify(connection: sqlite3.Connection, context: object) -> None:
        del connection, context
        raise AssertionError("simulated post-apply verification failure")

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(verify=failing_verify),
        )

    assert caught.value.code == "MIGRATION_FAILED"
    assert caught.value.exit_code == 5
    assert _user_version(database) == 1
    assert _history(database) == [(1, "v1_baseline")]
    with closing(sqlite3.connect(database)) as connection, connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review_ledger)")}
        after_rows = connection.execute(
            "SELECT id, display_name, quantity, unit_price_cents, status "
            "FROM review_ledger ORDER BY id"
        ).fetchall()
    assert "display_name" in columns and "label" not in columns
    assert after_rows == before_rows == [tuple(row) for row in oracle["ledger_v1"]]


def test_eligibility_requires_scope_and_current_source(tmp_path: Path) -> None:
    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)

    eligible = verify_migration_backup(
        bundle,
        config_home=profile,
        data_home=profile,
        db_path=profile / "quantide.db",
        expected_from=1,
    )
    assert eligible.from_version == 1
    assert eligible.db_schema == 1

    with pytest.raises(BackupEligibilityError) as caught:
        verify_migration_backup(
            bundle,
            config_home=profile,
            data_home=profile,
            db_path=profile / "quantide.db",
            expected_from=2,
        )
    assert caught.value.code == "BACKUP_VERSION_MISMATCH"


def test_cli_refuses_missing_backup_dir_for_pending(tmp_path, monkeypatch) -> None:
    profile = _copy_profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    from quantide.service.upgrade_cli import migrate_apply_payload

    payload, exit_code = migrate_apply_payload(registry=_registry())

    assert exit_code == 2
    assert payload["diagnostics"][0]["code"] == "MISSING_BACKUP_DIR"
    assert payload["data"]["pending"][0]["version"] == 2
    assert _user_version(profile / "quantide.db") == 1


def test_cli_eligible_backup_reports_migrated(tmp_path, monkeypatch) -> None:
    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    from quantide.service.upgrade_cli import migrate_apply_payload

    payload, exit_code = migrate_apply_payload(registry=_registry(), backup_dir=str(bundle))

    assert exit_code == 0
    assert payload["ok"] is True
    assert payload["status"] == "MIGRATED"
    data = payload["data"]
    assert data["from_version"] == 1 and data["to_version"] == 2
    assert data["applied"] == [V2_NAME]
    assert data["backup_verified"] is True
    assert data["source_modified"] is True
    assert data["lock_acquired"] is True
    assert _user_version(profile / "quantide.db") == 2
    # The applied history keeps the real v1 checksum and appends v2.
    with closing(sqlite3.connect(profile / "quantide.db")) as connection, connection:
        rows = connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert rows == [(1, BASELINE_CHECKSUM), (2, V2_CHECKSUM)]
    json.dumps(payload)  # stays JSON-serializable


def test_migration_lock_is_really_held_during_the_write(tmp_path: Path) -> None:
    from quantide.migrations.activity import MIGRATION_LOCK_NAME, probe_lock

    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    seen: list[bool] = []

    def apply(connection: sqlite3.Connection, context: object) -> None:
        seen.append(probe_lock(profile / MIGRATION_LOCK_NAME) is True)
        _apply_v2(connection, context)

    apply_pending_migrations(
        config_home=profile,
        data_home=profile,
        database=profile / "quantide.db",
        backup_dir=bundle,
        registry=_registry(apply=apply),
    )

    assert seen == [True]
    assert _user_version(profile / "quantide.db") == 2


def test_source_change_between_checks_aborts_before_any_write(tmp_path: Path, monkeypatch) -> None:
    from quantide.service import migrate_apply

    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    real_eligible = migrate_apply._eligible
    calls = {"n": 0}

    def changing_eligible(*args, **kwargs):
        result = real_eligible(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            # A business write lands after the first check but before the
            # migration lock is taken; the pre-write re-check must catch it.
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) "
                    "VALUES ('review-acct', '000002.SZ', 1, 10.0, 'race')"
                )
        return result

    monkeypatch.setattr(migrate_apply, "_eligible", changing_eligible)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SOURCE_MISMATCH"
    assert _user_version(database) == 1
    assert _history(database) == [(1, "v1_baseline")]


# ---------------------------------------------------------------------------
# Issue 1: a success must report post-write state, not the pre-migration plan.
# ---------------------------------------------------------------------------


def _two_step_registry(verify_v3=_verify_v2):
    """v1->v2 (AC-5109 rename) plus a distinct v3 step with its own checksum."""

    def apply_v3(connection: sqlite3.Connection, context: object) -> None:
        del context
        connection.execute("CREATE INDEX idx_orders_qtoid_v3 ON orders(qtoid)")

    return PRODUCTION_REGISTRY.with_migration(
        Migration(2, V2_NAME, V2_CHECKSUM, _apply_v2, _verify_v2)
    ).with_migration(
        Migration(3, "offline_v3", compute_checksum("test-only-v3"), apply_v3, verify_v3)
    )


def test_migrated_response_pending_is_post_write_not_pre_plan(tmp_path, monkeypatch):
    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    # The pre-migration diagnosis lists v2 as pending.
    from quantide.service.upgrade_cli import diagnose, migrate_apply_payload, render_text

    before = diagnose(config_home=profile, registry=_registry())
    assert [item.name for item in before.pending] == [V2_NAME]

    payload, exit_code = migrate_apply_payload(registry=_registry(), backup_dir=str(bundle))
    assert exit_code == 0
    assert payload["status"] == "MIGRATED"
    data = payload["data"]
    assert data["to_version"] == 2
    assert data["applied"] == [V2_NAME]
    # v2 was just applied, so the post-write pending list must be empty, not
    # the stale pre-plan that still listed v2.
    assert data["pending"] == []
    assert data["backup_required"] is False
    assert payload["diagnostics"] == []
    text = render_text(payload)
    assert "待执行迁移: 无" in text
    assert V2_NAME in text


def test_two_step_success_applies_both_and_reports_empty_pending(tmp_path, monkeypatch):
    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    from quantide.service.upgrade_cli import migrate_apply_payload

    payload, exit_code = migrate_apply_payload(
        registry=_two_step_registry(), backup_dir=str(bundle)
    )
    assert exit_code == 0
    assert payload["status"] == "MIGRATED"
    data = payload["data"]
    assert data["from_version"] == 1
    assert data["to_version"] == 3
    assert data["applied"] == [V2_NAME, "offline_v3"]
    assert data["pending"] == []
    assert data["backup_required"] is False
    assert _user_version(profile / "quantide.db") == 3


# ---------------------------------------------------------------------------
# Issue 2: v2 commits, v3 verify fails -> the real stored version is 2.
# ---------------------------------------------------------------------------


def test_v3_verify_failure_reports_partial_commit_at_v2(tmp_path, monkeypatch):
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    from quantide.service.upgrade_cli import migrate_apply_payload

    def failing_v3_verify(connection: sqlite3.Connection, context: object) -> None:
        del connection, context
        raise AssertionError("simulated v3 verify failure")

    payload, exit_code = migrate_apply_payload(
        registry=_two_step_registry(verify_v3=failing_v3_verify),
        backup_dir=str(bundle),
    )

    # The failure is real, but v2 already committed in its own transaction.
    assert exit_code == 5
    assert payload["status"] == "FAILED"
    assert payload["ok"] is False
    assert _user_version(database) == 2
    assert _history(database) == [(1, "v1_baseline"), (2, V2_NAME)]
    data = payload["data"]
    assert data["from_version"] == 1
    assert data["to_version"] == 2
    assert data["db_schema"] == 2
    assert data["applied"] == [V2_NAME]
    assert data["source_modified"] is True
    assert data["backup_verified"] is True
    assert data["lock_acquired"] is True
    assert data["rolled_back"] is True
    assert data["failed_stage"] == "verify"
    # v2 committed, so it is no longer pending; only the failed v3 step remains.
    assert data["pending"] == [
        {
            "version": 3,
            "name": "offline_v3",
            "checksum": compute_checksum("test-only-v3"),
        }
    ]
    assert payload["diagnostics"][0]["code"] == "MIGRATION_FAILED"


def test_v3_failure_text_reports_partial_commit(tmp_path, monkeypatch):
    profile = _copy_profile(tmp_path)
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    from quantide.service.upgrade_cli import migrate_apply_payload, render_text

    def failing_v3_verify(connection: sqlite3.Connection, context: object) -> None:
        del connection, context
        raise AssertionError("boom")

    payload, _ = migrate_apply_payload(
        registry=_two_step_registry(verify_v3=failing_v3_verify),
        backup_dir=str(bundle),
    )
    text = render_text(payload)
    assert V2_NAME in text
    assert "仅失败步骤回滚" in text
    assert "v2" in text


# ---------------------------------------------------------------------------
# Issue 3: eligibility requires set-equivalent logical schema and full history.
# ---------------------------------------------------------------------------


def test_source_index_added_after_backup_is_refused_before_any_write(tmp_path):
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    # A source-only index means the backup no longer equals the current logical
    # schema, so the write must be refused before the first transaction.
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE INDEX review_recent_orders ON orders(tm DESC)")
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SCHEMA_MISMATCH"
    assert caught.value.exit_code == 4
    assert caught.value.applied == ()
    assert caught.value.source_modified is False
    assert _snapshot(profile) == before
    assert _user_version(database) == 1
    assert _history(database) == [(1, "v1_baseline")]


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE INDEX extra_orders_tm ON orders(tm)",
        "CREATE VIEW order_view AS SELECT qtoid FROM orders",
        "CREATE TRIGGER order_trg AFTER INSERT ON orders BEGIN SELECT 1; END",
        "CREATE TABLE extra_fact (id INTEGER PRIMARY KEY)",
    ],
)
def test_source_schema_addition_is_refused(tmp_path, ddl):
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(ddl)
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SCHEMA_MISMATCH"
    assert _snapshot(profile) == before
    assert _user_version(database) == 1


def test_source_schema_removal_is_refused(tmp_path):
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP INDEX idx_trades_qtoid")
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SCHEMA_MISMATCH"
    assert _snapshot(profile) == before
    assert _user_version(database) == 1


def test_source_schema_modification_is_refused(tmp_path):
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP INDEX idx_trades_qtoid")
        connection.execute("CREATE INDEX idx_trades_qtoid ON trades(qtoid, tm)")
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SCHEMA_MISMATCH"
    assert _snapshot(profile) == before
    assert _user_version(database) == 1


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("applied_at", "'2026-01-01T00:00:00+00:00'"),
        ("app_version", "'9.9.9'"),
    ],
)
def test_history_metadata_change_is_refused(tmp_path, column, value):
    profile = _copy_profile(tmp_path)
    database = profile / "quantide.db"
    bundle = tmp_path / "bundle"
    _bundle(profile, bundle)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(f"UPDATE schema_migrations SET {column} = {value} WHERE version = 1")
    before = _snapshot(profile)

    with pytest.raises(ApplyRefused) as caught:
        apply_pending_migrations(
            config_home=profile,
            data_home=profile,
            database=database,
            backup_dir=bundle,
            registry=_registry(),
        )

    assert caught.value.code == "BACKUP_SOURCE_MISMATCH"
    assert _snapshot(profile) == before
    assert _user_version(database) == 1


def test_backup_schema_superset_of_source_is_refused() -> None:
    """A backup carrying schema the live source lacks cannot roll it back."""
    from quantide.migrations.backup_eligibility import (
        BackupEligibilityError,
        DatabaseState,
        _require_source_state,
    )

    source = DatabaseState(
        user_version=1,
        history=((1, "v1_baseline", "sha256:x", "t", "0.6.0"),),
        schema_objects=(("table", "orders", "orders", "CREATE TABLE orders(x)"),),
        business_digest="d",
        tables=("orders",),
    )
    backup = DatabaseState(
        user_version=1,
        history=source.history,
        schema_objects=source.schema_objects
        + (("index", "backup_only", "orders", "CREATE INDEX backup_only ON orders(x)"),),
        business_digest="d",
        tables=("orders",),
    )

    with pytest.raises(BackupEligibilityError) as caught:
        _require_source_state(backup, source, 1)
    assert caught.value.code == "BACKUP_SCHEMA_MISMATCH"
