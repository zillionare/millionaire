"""Read-only doctor / migrate check state mapping and test-only planning."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState
from quantide.migrations import (
    DATA_MANIFEST_NAME,
    PRODUCTION_REGISTRY,
    initialize_v1_profile,
)
from quantide.migrations.registry import Migration, MigrationRegistry, compute_checksum
from quantide.service.upgrade_cli import (
    EXIT_CURRENT,
    EXIT_INCOMPATIBLE,
    EXIT_MIGRATION_REQUIRED,
    EXIT_REQUEST,
    doctor_payload,
    migrate_apply_payload,
    migrate_check_payload,
    render_text,
)
from quantide.storage_versions import get_version_info

DATABASE_FILE_NAME = "quantide.db"


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(item.relative_to(directory)): item.read_bytes()
        for item in sorted(directory.rglob("*"))
        if item.is_file()
    }


@pytest.fixture()
def profile(tmp_path, monkeypatch):
    """Create a real paired profile outside the checkout and select it."""
    from quantide.config.paths import set_app_config_dir_override

    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir(parents=True)
    data_home.mkdir()
    initialize_v1_profile(config_home, data_home=data_home)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    previous_override = set_app_config_dir_override(None)
    try:
        yield config_home, data_home
    finally:
        set_app_config_dir_override(previous_override)


def _test_v2_registry() -> MigrationRegistry:
    def apply(connection: sqlite3.Connection, context: object) -> None:
        del connection, context

    def verify(connection: sqlite3.Connection, context: object) -> None:
        del connection, context

    return PRODUCTION_REGISTRY.with_migration(
        Migration(
            version=2,
            name="test_only_add_marker",
            checksum=compute_checksum("test-only-v2"),
            apply=apply,
            verify=verify,
        )
    )


def test_doctor_reports_current_versions_and_no_pending(profile):
    config_home, _data_home = profile
    versions = get_version_info()

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_CURRENT
    assert payload["command"] == "doctor"
    assert payload["ok"] is True
    assert payload["status"] == "CURRENT"
    data = payload["data"]
    assert data["app_version"] == versions.app_version
    assert data["db_schema"] == 1
    assert data["target_db_schema"] == PRODUCTION_REGISTRY.latest_version
    assert data["config"] == 1
    assert data["data_layout"] == 1
    assert data["pending"] == []
    assert data["backup_required"] is False
    assert data["wizard_completed"] is False
    assert data["versions"]["skill"] == versions.skill_version
    assert payload["diagnostics"] == []


def test_migrate_check_current_has_no_pending(profile):
    config_home, _data_home = profile

    payload, exit_code = migrate_check_payload(config_home=config_home)

    assert exit_code == EXIT_CURRENT
    assert payload["command"] == "migrate.check"
    assert payload["status"] == "CURRENT"
    assert payload["data"]["pending"] == []
    assert payload["data"]["backup_required"] is False


def test_missing_profile_is_not_reported_as_a_successful_migration(tmp_path):
    config_home = tmp_path / "empty-config"
    config_home.mkdir()

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_REQUEST
    assert payload["ok"] is False
    assert payload["status"] == "MISSING"
    assert payload["data"]["db_schema"] is None
    assert payload["data"]["pending"] == []
    assert payload["diagnostics"][0]["code"] == "MISSING"
    assert list(config_home.iterdir()) == []


def test_empty_database_file_is_reported_distinctly(tmp_path):
    config_home = tmp_path / "empty-db"
    config_home.mkdir()
    (config_home / DATABASE_FILE_NAME).write_bytes(b"")

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_REQUEST
    assert payload["status"] == "EMPTY"
    assert (config_home / DATABASE_FILE_NAME).stat().st_size == 0


def test_test_only_v1_to_v2_registry_reports_migration_required(profile):
    config_home, _data_home = profile

    payload, exit_code = migrate_check_payload(
        config_home=config_home,
        registry=_test_v2_registry(),
    )

    assert exit_code == EXIT_MIGRATION_REQUIRED
    assert payload["ok"] is False
    assert payload["status"] == "MIGRATION_REQUIRED"
    data = payload["data"]
    assert data["db_schema"] == 1
    assert data["target_db_schema"] == 2
    assert data["backup_required"] is True
    assert data["pending"] == [
        {
            "version": 2,
            "name": "test_only_add_marker",
            "checksum": compute_checksum("test-only-v2"),
        }
    ]
    assert payload["diagnostics"][0]["code"] == "MIGRATION_REQUIRED"


def test_production_registry_never_invents_pending_steps(profile):
    config_home, _data_home = profile

    payload, exit_code = migrate_check_payload(config_home=config_home)

    assert exit_code == EXIT_CURRENT
    assert payload["data"]["pending"] == []
    assert payload["data"]["target_db_schema"] == 1


def test_legacy_unversioned_database_is_refused(tmp_path):
    config_home = tmp_path / "legacy"
    config_home.mkdir()
    database = config_home / DATABASE_FILE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE old_orders (id INTEGER PRIMARY KEY)")
    before = _snapshot(config_home)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.UNVERSIONED_LEGACY.value
    message = payload["diagnostics"][0]["message"]
    assert "v0.5" in message and "不支持" in message
    assert "migrate apply" not in message
    assert _snapshot(config_home) == before


def test_newer_database_is_refused_without_modification(profile):
    config_home, _data_home = profile
    database = config_home / DATABASE_FILE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (2, 'future_only_migration', ?, '2026-01-01T00:00:00Z', '0.7.0')",
            ("sha256:" + "1" * 64,),
        )
        connection.execute("PRAGMA user_version = 2")
    before = _snapshot(config_home)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.DATABASE_NEWER.value
    assert _snapshot(config_home) == before


def test_checksum_mismatch_is_refused(profile):
    config_home, _data_home = profile
    database = config_home / DATABASE_FILE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE schema_migrations SET checksum = ?",
            ("sha256:" + "0" * 64,),
        )
    before = _snapshot(config_home)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.CHECKSUM_MISMATCH.value
    assert _snapshot(config_home) == before


@pytest.mark.parametrize(
    ("manifest_name", "field", "state"),
    [
        ("config_manifest.json", "config_version", StorageState.CONFIG_NEWER),
        ("data_manifest.json", "data_layout_version", StorageState.DATA_LAYOUT_NEWER),
    ],
)
def test_newer_manifest_versions_are_refused(profile, manifest_name, field, state):
    import json

    config_home, data_home = profile
    path = (config_home if manifest_name == "config_manifest.json" else data_home) / manifest_name
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload[field] = 2
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = _snapshot(config_home) | _snapshot(data_home)

    envelope_payload, exit_code = migrate_check_payload(config_home=config_home)

    assert exit_code == EXIT_INCOMPATIBLE
    assert envelope_payload["status"] == state.value
    assert envelope_payload["diagnostics"][0]["code"] == state.value
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_cross_profile_pairing_is_refused(tmp_path, monkeypatch):
    config_a = tmp_path / "a" / "config"
    data_a = tmp_path / "a" / "data"
    config_b = tmp_path / "b" / "config"
    data_b = tmp_path / "b" / "data"
    for path in (config_a, data_a, config_b, data_b):
        path.mkdir(parents=True)
    initialize_v1_profile(config_a, data_home=data_a)
    initialize_v1_profile(config_b, data_home=data_b)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_b))
    before = _snapshot(config_a) | {
        f"data/{key}": value for key, value in _snapshot(data_b).items()
    }

    payload, exit_code = doctor_payload(config_home=config_a)

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.VERSION_TABLE_INCONSISTENT.value
    assert "profile" in payload["diagnostics"][0]["message"]
    after = _snapshot(config_a) | {f"data/{key}": value for key, value in _snapshot(data_b).items()}
    assert after == before


def test_partial_profile_is_unknown_not_current(profile):
    config_home, data_home = profile
    (data_home / DATA_MANIFEST_NAME).unlink()

    payload, exit_code = doctor_payload(config_home=config_home)

    # Both roots are still present but the pair is incomplete.
    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.UNKNOWN.value
    assert not (data_home / DATA_MANIFEST_NAME).exists()


def test_held_profile_lock_is_reported_without_touching_the_lock(profile):
    import os

    from filelock import FileLock

    from quantide.core.kernel_lock import hold_lock

    config_home, data_home = profile
    lock_path = config_home / "quantide.initialize.lock"
    lock_path.write_bytes(b"existing-lock-bytes")
    before = _snapshot(config_home) | _snapshot(data_home)

    if os.name == "nt":
        held = hold_lock(lock_path, create=False)
        try:
            payload, exit_code = doctor_payload(config_home=config_home)
        finally:
            held.release()
    else:
        with FileLock(str(lock_path), timeout=0):
            payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == 5
    assert payload["status"] == StorageState.LOCKED.value
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_unmerged_wal_refuses_without_creating_sidecars(profile):
    config_home, data_home = profile
    wal = config_home / f"{DATABASE_FILE_NAME}-wal"
    wal.write_bytes(b"unmerged-wal-bytes")
    before = _snapshot(config_home) | _snapshot(data_home)

    payload, exit_code = doctor_payload(config_home=config_home)

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.UNKNOWN.value
    assert not (config_home / f"{DATABASE_FILE_NAME}-shm").exists()
    assert not (config_home / f"{DATABASE_FILE_NAME}-journal").exists()
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_paired_profile_can_move_when_both_roots_move_together(tmp_path, monkeypatch):
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir()
    data_home.mkdir()
    initialize_v1_profile(config_home, data_home=data_home)

    moved_config = tmp_path / "moved-config"
    moved_data = tmp_path / "moved-data"
    config_home.rename(moved_config)
    data_home.rename(moved_data)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(moved_data))

    payload, exit_code = doctor_payload(config_home=moved_config)

    assert exit_code == EXIT_CURRENT
    assert payload["status"] == StorageState.CURRENT.value
    assert payload["data"]["data_home_resolved"] is True


def test_text_rendering_is_actionable_and_path_free(profile):
    config_home, _data_home = profile
    payload, _exit_code = doctor_payload(config_home=config_home)

    text = render_text(payload)

    assert "Millionaire doctor" in text
    assert "状态: CURRENT" in text
    assert "待执行迁移: 无" in text
    assert f"Skill 版本: {get_version_info().skill_version}" in text
    assert "未分发" not in text
    assert str(config_home) not in text
    assert str(profile[1]) not in text


def test_text_rendering_lists_pending_and_marks_blocked_states(profile, tmp_path):
    config_home, _data_home = profile

    pending_payload, _code = migrate_check_payload(
        config_home=config_home, registry=_test_v2_registry()
    )
    pending_text = render_text(pending_payload)
    assert "待执行迁移:" in pending_text
    assert "- v2 test_only_add_marker" in pending_text

    missing_home = tmp_path / "missing-home"
    missing_home.mkdir()
    (missing_home / DATABASE_FILE_NAME).write_bytes(b"")
    blocked_payload, _code = doctor_payload(config_home=missing_home)
    blocked_text = render_text(blocked_payload)
    assert "待执行迁移: 未计算" in blocked_text
    assert "EMPTY" in blocked_text


@pytest.mark.parametrize("command", ["doctor", "migrate"])
def test_diagnostics_never_echo_the_config_home(tmp_path, command):
    config_home = tmp_path / "sensitive-config-name"
    config_home.mkdir()
    payload, _exit_code = (
        doctor_payload(config_home=config_home)
        if command == "doctor"
        else migrate_check_payload(config_home=config_home)
    )
    rendered = str(payload)
    assert str(config_home) not in rendered
    assert str(tmp_path) not in rendered


def test_migrate_apply_current_is_a_read_only_noop(profile):
    config_home, data_home = profile
    destination = config_home.parent / "backup-target"
    before = _snapshot(config_home) | _snapshot(data_home)

    payload, exit_code = migrate_apply_payload(config_home=config_home, backup_dir=str(destination))

    assert exit_code == EXIT_CURRENT
    assert payload["command"] == "migrate.apply"
    assert payload["ok"] is True
    assert payload["status"] == "CURRENT"
    data = payload["data"]
    assert data["pending"] == []
    assert data["from_version"] == 1 and data["to_version"] == 1
    assert data["applied"] == []
    assert data["backup_dir"] == str(destination)
    assert data["backup_created"] is False
    assert data["backup_verified"] is False
    assert data["source_modified"] is False
    assert data["lock_acquired"] is False
    assert payload["diagnostics"] == []
    assert not destination.exists()
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_migrate_apply_pending_without_an_eligible_backup_is_refused(profile):
    config_home, data_home = profile
    destination = config_home.parent / "backup-target"
    before = _snapshot(config_home) | _snapshot(data_home)

    payload, exit_code = migrate_apply_payload(
        config_home=config_home,
        registry=_test_v2_registry(),
        backup_dir=str(destination),
    )

    # A missing bundle can never authorize a write: refuse before touching it.
    assert exit_code == EXIT_REQUEST
    assert payload["ok"] is False
    assert payload["status"] == "MIGRATION_REQUIRED"
    assert payload["exit_code"] == EXIT_REQUEST
    data = payload["data"]
    assert data["pending"] == [
        {
            "version": 2,
            "name": "test_only_add_marker",
            "checksum": compute_checksum("test-only-v2"),
        }
    ]
    assert data["from_version"] == 1 and data["to_version"] == 1
    assert data["applied"] == []
    assert data["backup_created"] is False
    assert data["source_modified"] is False
    assert payload["diagnostics"][0]["code"] == "BUNDLE_NOT_FOUND"
    assert not destination.exists()
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_migrate_apply_pending_without_backup_dir_is_a_request_error(profile):
    config_home, data_home = profile
    before = _snapshot(config_home) | _snapshot(data_home)

    payload, exit_code = migrate_apply_payload(
        config_home=config_home, registry=_test_v2_registry()
    )

    assert exit_code == EXIT_REQUEST
    assert payload["ok"] is False
    assert payload["status"] == "MIGRATION_REQUIRED"
    assert payload["diagnostics"][0]["code"] == "MISSING_BACKUP_DIR"
    assert payload["data"]["backup_created"] is False
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_migrate_apply_refuses_damaged_states_without_writing(tmp_path):
    config_home = tmp_path / "legacy"
    config_home.mkdir()
    database = config_home / DATABASE_FILE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE old_orders (id INTEGER PRIMARY KEY)")
    before = _snapshot(config_home)

    payload, exit_code = migrate_apply_payload(
        config_home=config_home, backup_dir=str(tmp_path / "backup")
    )

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.UNVERSIONED_LEGACY.value
    assert payload["ok"] is False
    assert not (tmp_path / "backup").exists()
    assert _snapshot(config_home) == before


def test_migrate_apply_refuses_a_newer_database(profile):
    config_home, data_home = profile
    database = config_home / DATABASE_FILE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (2, 'future_only_migration', ?, '2026-01-01T00:00:00Z', '0.7.0')",
            ("sha256:" + "1" * 64,),
        )
        connection.execute("PRAGMA user_version = 2")
    before = _snapshot(config_home) | _snapshot(data_home)

    payload, exit_code = migrate_apply_payload(
        config_home=config_home, backup_dir=str(config_home.parent / "backup")
    )

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.DATABASE_NEWER.value
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_migrate_apply_refuses_a_checksum_mismatch(profile):
    config_home, data_home = profile
    database = config_home / DATABASE_FILE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE schema_migrations SET checksum = ?", ("sha256:" + "0" * 64,))
    before = _snapshot(config_home) | _snapshot(data_home)

    payload, exit_code = migrate_apply_payload(
        config_home=config_home, backup_dir=str(config_home.parent / "backup")
    )

    assert exit_code == EXIT_INCOMPATIBLE
    assert payload["status"] == StorageState.CHECKSUM_MISMATCH.value
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_migrate_apply_reports_a_held_lock_without_touching_it(profile):
    import os

    from filelock import FileLock

    from quantide.core.kernel_lock import hold_lock

    config_home, data_home = profile
    lock_path = config_home / "quantide.initialize.lock"
    lock_path.write_bytes(b"existing-lock-bytes")
    before = _snapshot(config_home) | _snapshot(data_home)

    if os.name == "nt":
        held = hold_lock(lock_path, create=False)
        try:
            payload, exit_code = migrate_apply_payload(
                config_home=config_home, backup_dir=str(config_home.parent / "backup")
            )
        finally:
            held.release()
    else:
        with FileLock(str(lock_path), timeout=0):
            payload, exit_code = migrate_apply_payload(
                config_home=config_home, backup_dir=str(config_home.parent / "backup")
            )

    assert exit_code == 5
    assert payload["status"] == StorageState.LOCKED.value
    assert _snapshot(config_home) | _snapshot(data_home) == before


def test_cli_dispatches_migrate_apply_json_as_a_current_noop(profile, tmp_path, capsys):
    import json

    from quantide import cli

    config_home, data_home = profile
    destination = tmp_path / "backup-target"
    before = _snapshot(config_home) | _snapshot(data_home)

    exit_code = cli.main(["migrate", "apply", "--backup-dir", str(destination), "--json"])

    assert exit_code == EXIT_CURRENT
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "migrate.apply"
    assert payload["ok"] is True and payload["status"] == "CURRENT"
    assert payload["data"]["pending"] == []
    assert payload["data"]["backup_created"] is False
    assert not destination.exists()
    assert _snapshot(config_home) | _snapshot(data_home) == before
