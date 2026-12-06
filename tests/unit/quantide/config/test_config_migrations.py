"""AC-5110 config-manifest migration: success, preservation and fail-closed.

Every test runs against a real, freshly initialized paired v1 profile in a
pytest temporary directory. The migration's only successor (v2) is test-only:
production keeps ``CONFIG_VERSION == 1`` and registers no v2, which the last
test pins so a future change cannot quietly ship the test step.
"""

from __future__ import annotations

import json
import os
import sqlite3
import traceback
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest

from quantide.data.schema_guard import StorageState
from quantide.migrations import PRODUCTION_REGISTRY, config_upgrade
from quantide.migrations.config_upgrade import ConfigMigrationError, ConfigMigrationStep
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.manifests import inspect_config_payload
from quantide.migrations.registry import compute_checksum
from quantide.storage_versions import CONFIG_VERSION

STEP = ConfigMigrationStep(1, 2, "test_v2_manifest", compute_checksum("test-v2-manifest-only"))
migrate_config_manifest = partial(config_upgrade.migrate_config_manifest, registry=(STEP,))
BACKUP_CONFIG = Path("profile_core/config/config_manifest.json")


def _profile(tmp_path: Path) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    initialize_v1_profile(profile, data_home=profile)
    return profile


def _manifest(profile: Path) -> Path:
    return profile / "config_manifest.json"


def _read(profile: Path) -> dict:
    return json.loads(_manifest(profile).read_text(encoding="utf-8"))


def _write(profile: Path, payload: dict) -> None:
    _manifest(profile).write_text(json.dumps(payload), encoding="utf-8")


def test_successor_preserves_unknown_fields_and_leaves_database_bytes(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    old = _read(profile)
    old["display_preferences"] = {"density": "compact", "page_size": 25}
    old["workspace_note"] = "keep"
    _write(profile, old)
    manifest_before = _manifest(profile).read_bytes()
    database = profile / "quantide.db"
    db_before = database.read_bytes()

    result = migrate_config_manifest(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "pre-config-upgrade",
        target_version=2,
    )

    new = _read(profile)
    assert result.from_version == 1 and result.to_version == 2
    assert new["config_version"] == 2
    assert new["profile_id"] == old["profile_id"]
    assert new["display_preferences"] == old["display_preferences"]
    assert new["workspace_note"] == "keep"
    assert result.warnings == ("CONFIG_UNKNOWN_FIELDS_PRESERVED",)
    assert result.preserved_field_count == 2
    assert (result.step_name, result.step_checksum) == (STEP.name, STEP.checksum)
    assert new["last_migration"] == {
        "name": STEP.name,
        "checksum": STEP.checksum,
        "from_version": 1,
        "to_version": 2,
        "applied_at": new["updated_at"],
    }
    assert database.read_bytes() == db_before
    backup = tmp_path / "pre-config-upgrade"
    assert backup.is_dir()
    assert (backup / BACKUP_CONFIG).read_bytes() == manifest_before
    assert inspect_config_payload(new).state is StorageState.CONFIG_NEWER


@pytest.mark.parametrize("location", ["top", "nested", "array", "data_manifest"])
def test_sensitive_field_is_refused_without_derived_copies_or_diagnostic_leak(
    tmp_path: Path, location: str, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    profile = _profile(tmp_path)
    secret = f"synthetic-ac5110-{uuid4().hex}"
    path = profile / "data_manifest.json" if location == "data_manifest" else _manifest(profile)
    old = json.loads(path.read_bytes())
    if location == "top":
        old["tushare_token"] = secret
    elif location == "nested":
        old["preferences"] = {f"password-{secret}": secret}
    else:
        old["preferences"] = [{"API-Key": secret}, {"sessionKey": secret}]
    path.write_text(json.dumps(old), encoding="utf-8")
    before = {p: p.read_bytes() for p in profile.iterdir() if p.is_file()}
    capsys.readouterr()

    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=tmp_path / "backup",
            target_version=2,
        )

    error = caught.value
    assert error.code == "CONFIG_SENSITIVE_FIELD_REFUSED"
    capture = capsys.readouterr()
    diagnostics = json.dumps(error.as_dict())
    rendered = "".join(traceback.format_exception(error))
    if any(secret in text for text in (diagnostics, rendered, capture.out, capture.err, caplog.text)):
        pytest.fail("synthetic credential leaked to a diagnostic")
    after = {p: p.read_bytes() for p in profile.iterdir() if p.is_file()}
    if after != before:
        pytest.fail("original profile bytes changed or a derived file was created")
    assert set(tmp_path.iterdir()) == {profile}


def test_missing_critical_field_is_refused_and_original_is_untouched(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    old = _read(profile)
    del old["stores"]
    _write(profile, old)
    manifest_before = _manifest(profile).read_bytes()

    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=tmp_path / "backup",
            target_version=2,
        )

    assert caught.value.code == "CONFIG_CRITICAL_FIELD_INVALID"
    assert _manifest(profile).read_bytes() == manifest_before
    assert not (tmp_path / "backup").exists()


def test_newer_manifest_version_is_refused(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    old = _read(profile)
    old["config_version"] = 9
    _write(profile, old)
    manifest_before = _manifest(profile).read_bytes()

    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=tmp_path / "backup",
            target_version=2,
        )

    assert caught.value.code == "CONFIG_NEWER"
    assert _manifest(profile).read_bytes() == manifest_before
    assert not (tmp_path / "backup").exists()


@pytest.mark.parametrize("target_version", [CONFIG_VERSION, 99, True, None])
def test_invalid_target_version_is_refused(tmp_path: Path, target_version: int | None) -> None:
    profile = _profile(tmp_path)
    before = _manifest(profile).read_bytes()
    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=tmp_path / "backup",
            target_version=target_version,
        )
    assert caught.value.code == "CONFIG_STEP_UNAVAILABLE"
    assert _manifest(profile).read_bytes() == before
    assert not (tmp_path / "backup").exists()


def test_existing_backup_target_is_refused_without_touching_manifest(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    backup = tmp_path / "already-here"
    backup.mkdir()
    manifest_before = _manifest(profile).read_bytes()

    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=backup,
            target_version=2,
        )

    assert caught.value.code == "BACKUP_TARGET_EXISTS"
    assert _manifest(profile).read_bytes() == manifest_before


def test_backup_failure_keeps_manifest_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _profile(tmp_path)
    manifest_before = _manifest(profile).read_bytes()

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(
        "quantide.migrations.config_upgrade.create_profile_bundle", _boom
    )

    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=tmp_path / "backup",
            target_version=2,
        )

    assert caught.value.code == "BACKUP_FAILED"
    assert caught.value.stage == "backup"
    assert _manifest(profile).read_bytes() == manifest_before


@pytest.mark.parametrize("after_replace", [False, True])
def test_write_failure_keeps_original_manifest_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_replace: bool,
) -> None:
    profile = _profile(tmp_path)
    manifest_before = _manifest(profile).read_bytes()

    replace = os.replace
    attempts = 0

    def _failing_replace(source, target, *args, **kwargs):
        nonlocal attempts
        if Path(target) == _manifest(profile):
            attempts += 1
            if attempts == 1:
                if after_replace:
                    replace(source, target, *args, **kwargs)
                raise OSError("synthetic write failure")
        return replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", _failing_replace)

    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(
            config_home=profile,
            data_home=profile,
            backup_dir=tmp_path / "backup",
            target_version=2,
        )

    assert caught.value.code == "CONFIG_WRITE_FAILED"
    assert caught.value.stage == "write"
    assert _manifest(profile).read_bytes() == manifest_before
    assert (tmp_path / "backup" / BACKUP_CONFIG).read_bytes() == manifest_before
    assert attempts == (2 if after_replace else 1)


def test_production_still_refuses_v2_and_registers_no_successor(tmp_path: Path) -> None:
    """The test-only v2 step must never become a shipped production version."""
    assert CONFIG_VERSION == 1

    assert [migration.version for migration in PRODUCTION_REGISTRY.migrations] == [1]
    profile = _profile(tmp_path)
    before = _manifest(profile).read_bytes()
    backup = tmp_path / "backup"
    with pytest.raises(ConfigMigrationError, match="受信任") as caught:
        config_upgrade.migrate_config_manifest(profile, profile, backup, target_version=2)
    assert caught.value.code == "CONFIG_STEP_UNAVAILABLE"
    assert _manifest(profile).read_bytes() == before
    assert not backup.exists()


def _change_business_config(database: Path) -> None:
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("INSERT INTO app_state (id, app_host) VALUES (1, '127.0.0.2')")


@pytest.mark.parametrize("changed_file", ["config", "db"])
def test_same_version_change_on_lock_entry_keeps_new_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_file: str,
) -> None:
    profile = _profile(tmp_path)
    backup = tmp_path / "backup"
    lock = config_upgrade.exclusive_profile
    changed = _read(profile) | {"preferences": {"density": "compact"}}
    database = profile / "quantide.db"
    changed_path = database if changed_file == "db" else _manifest(profile)
    original = changed_path.read_bytes()
    intervening: bytes | None = None

    @contextmanager
    def _with_intervening_change(config_home, data_home):
        nonlocal intervening
        if changed_file == "db":
            _change_business_config(database)
        else:
            _write(profile, changed)
        intervening = changed_path.read_bytes()
        with lock(config_home, data_home) as activity:
            yield activity

    monkeypatch.setattr(config_upgrade, "exclusive_profile", _with_intervening_change)
    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(profile, profile, backup, target_version=2)
    assert caught.value.code == "CONFIG_CHANGED"
    assert intervening is not None and intervening != original
    assert changed_path.read_bytes() == intervening
    assert _read(profile)["config_version"] == 1
    assert not backup.exists()


@pytest.mark.parametrize("changed_file", ["db", "config", "data", "backup"])
def test_real_backup_cannot_authorize_write_after_same_version_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_file: str,
) -> None:
    profile = _profile(tmp_path)
    backup = tmp_path / "backup"
    old_manifest = _manifest(profile).read_bytes()
    create_backup = config_upgrade.create_profile_bundle
    database = profile / "quantide.db"
    expected_sources = {}

    def _backup_then_change(config_home, data_home, destination, **kwargs):
        result = create_backup(config_home, data_home, destination, **kwargs)
        if changed_file == "db":
            _change_business_config(database)
        else:
            paths = {
                "config": _manifest(profile), "data": profile / "data_manifest.json",
                "backup": destination / BACKUP_CONFIG,
            }
            path = paths[changed_file]
            doc = json.loads(path.read_bytes()) | {"drift": True}
            path.write_text(json.dumps(doc), encoding="utf-8")
        for path in (database, _manifest(profile), profile / "data_manifest.json"):
            expected_sources[path] = path.read_bytes()
        return result

    monkeypatch.setattr(config_upgrade, "create_profile_bundle", _backup_then_change)
    with pytest.raises(ConfigMigrationError) as caught:
        migrate_config_manifest(profile, profile, backup, target_version=2)
    assert caught.value.code == "BACKUP_UNVERIFIED"
    assert _read(profile)["config_version"] == 1
    assert expected_sources == {path: path.read_bytes() for path in expected_sources}
    if changed_file != "backup":
        assert (backup / BACKUP_CONFIG).read_bytes() == old_manifest
