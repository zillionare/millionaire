"""v1 single-database backup manifest: explicit publish and strict read-only checks.

The manifest is deliberately not a complete restorable backup. These real-file
tests use only pytest temporary directories and the previously published cold
snapshot primitive.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from quantide.migrations.backup import snapshot_stopped_database
from quantide.migrations.backup_manifest import (
    BACKUP_MANIFEST_NAME,
    BACKUP_MANIFEST_VERSION,
    SNAPSHOT_RELATIVE_PATH,
    DatabaseBackupManifest,
    ManifestError,
    verify_database_backup_manifest,
    write_database_backup_manifest,
)
from quantide.migrations.baseline import create_v1_database
from scripts.artifact_paths import ROOT

CREATED_AT = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)


def _source(tmp_path: Path) -> Path:
    directory = tmp_path / "live"
    directory.mkdir()
    database = directory / "quantide.db"
    create_v1_database(database, app_version="0.6.0")
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) "
            "VALUES ('p1', 'AAPL', 1, 10, 'order-1')"
        )
    return database


def _backup_root(tmp_path: Path) -> Path:
    root = tmp_path / "backup"
    (root / "config").mkdir(parents=True)
    return root


def _snapshot(tmp_path: Path):
    database = _source(tmp_path)
    root = _backup_root(tmp_path)
    snapshot = snapshot_stopped_database(database, root / SNAPSHOT_RELATIVE_PATH)
    return snapshot, root


def _manifest_path(root: Path) -> Path:
    return root / BACKUP_MANIFEST_NAME


def _read_manifest(root: Path) -> dict[str, object]:
    return json.loads(_manifest_path(root).read_text(encoding="utf-8"))


def _write_manifest(root: Path, payload: dict[str, object]) -> None:
    _manifest_path(root).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def test_manifest_records_only_the_verified_single_database_snapshot(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    snapshot_bytes = snapshot.path.read_bytes()

    manifest = write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)

    assert isinstance(manifest, DatabaseBackupManifest)
    assert manifest.manifest_path == _manifest_path(root).resolve()
    assert manifest.snapshot_path == snapshot.path
    assert manifest.db_schema == 1
    assert manifest.bytes == snapshot.bytes
    assert manifest.sha256 == snapshot.sha256
    payload = _read_manifest(root)
    assert payload == {
        "backup_version": BACKUP_MANIFEST_VERSION,
        "scope": "database_snapshot",
        "complete_backup": False,
        "reason": "manual",
        "created_at": "2026-12-03T00:00:00Z",
        "versions": {"db_schema": 1},
        "includes": {
            "database": True,
            "config": False,
            "data": False,
            "user_files": False,
        },
        "files": [
            {
                "path": SNAPSHOT_RELATIVE_PATH,
                "bytes": snapshot.bytes,
                "sha256": snapshot.sha256,
            }
        ],
    }
    assert snapshot.path.read_bytes() == snapshot_bytes
    if os.name != "nt":
        assert stat.S_IMODE(_manifest_path(root).stat().st_mode) == 0o600


def test_verification_is_read_only_and_rehashes_the_real_snapshot(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)
    before = _tree_bytes(root)

    verified = verify_database_backup_manifest(root)

    assert verified.manifest_path == _manifest_path(root).resolve()
    assert verified.snapshot_path == snapshot.path
    assert verified.bytes == snapshot.bytes
    assert verified.sha256 == snapshot.sha256
    assert verified.db_schema == 1
    assert _tree_bytes(root) == before


def test_existing_manifest_is_refused_without_modification(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    _manifest_path(root).write_text("existing", encoding="utf-8")

    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    assert _manifest_path(root).read_text(encoding="utf-8") == "existing"
    assert str(tmp_path) not in str(caught.value)


def test_existing_manifest_also_blocks_verification(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    _manifest_path(root).write_text("not json", encoding="utf-8")

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)

    assert caught.value.stage == "manifest"


def test_snapshot_must_live_at_the_fixed_relative_path(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    wrong = root / "elsewhere" / "quantide.db"
    wrong.parent.mkdir()
    wrong.write_bytes(snapshot.path.read_bytes())
    misplaced = replace(snapshot, path=wrong)

    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(misplaced, root, created_at=CREATED_AT)

    assert caught.value.stage == "snapshot"
    assert not _manifest_path(root).exists()


def test_snapshot_changed_after_publication_is_refused(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    data = snapshot.path.read_bytes()
    snapshot.path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))

    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)

    assert caught.value.stage == "snapshot"
    assert not _manifest_path(root).exists()


def test_root_inside_the_checkout_or_a_symlink_alias_is_refused(tmp_path):
    snapshot, _root = _snapshot(tmp_path)
    direct = ROOT / "manifest-backup-must-not-exist"
    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(snapshot, direct, created_at=CREATED_AT)
    assert caught.value.stage == "path"
    assert not direct.exists()

    alias = tmp_path / "checkout-alias"
    alias.symlink_to(ROOT, target_is_directory=True)
    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(snapshot, alias / "manifest-backup", created_at=CREATED_AT)
    assert caught.value.stage == "path"


def test_injected_publish_failure_leaves_no_manifest_or_staging(tmp_path, monkeypatch):
    snapshot, root = _snapshot(tmp_path)
    foreign = root / "someone-else.txt"
    foreign.write_text("keep", encoding="utf-8")
    import quantide.migrations.backup_manifest as module

    def fail(*args, **kwargs):
        del args, kwargs
        raise OSError("injected SECRET /private/path")

    monkeypatch.setattr(module.os, "link", fail)

    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)

    assert caught.value.stage == "publish"
    assert "SECRET" not in str(caught.value)
    assert not _manifest_path(root).exists()
    assert foreign.read_text(encoding="utf-8") == "keep"
    assert sorted(item.name for item in root.iterdir()) == [
        "config",
        "someone-else.txt",
    ]


def test_injected_staging_write_failure_leaves_no_manifest_or_staging(tmp_path, monkeypatch):
    snapshot, root = _snapshot(tmp_path)
    import quantide.migrations.backup_manifest as module

    def fail(*args, **kwargs):
        del args, kwargs
        raise OSError("injected SECRET /private/path")

    monkeypatch.setattr(module.os, "fsync", fail)

    with pytest.raises(ManifestError) as caught:
        write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)

    assert caught.value.stage == "publish"
    assert "SECRET" not in str(caught.value)
    assert not _manifest_path(root).exists()
    assert sorted(item.name for item in root.iterdir()) == ["config"]


def test_tampered_snapshot_byte_is_rejected(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)
    data = snapshot.path.read_bytes()
    snapshot.path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)

    assert caught.value.stage in {"digest", "size"}


def test_missing_snapshot_is_rejected(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)
    snapshot.path.unlink()

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)

    assert caught.value.stage == "missing"


@pytest.mark.parametrize(
    ("mutate", "stage"),
    [
        (lambda p: p.update(backup_version=2), "manifest"),
        (lambda p: p.update(scope="full_profile"), "manifest"),
        (lambda p: p.update(complete_backup=True), "manifest"),
        (lambda p: p["includes"].update(config=True), "manifest"),
        (lambda p: p["includes"].update(data=True), "manifest"),
        (lambda p: p["files"][0].update(path="../escape.db"), "path"),
        (lambda p: p["files"][0].update(path="/absolute/quantide.db"), "path"),
        (lambda p: p["files"][0].update(path="config\\quantide.db"), "path"),
        (lambda p: p["files"][0].update(path="config/./quantide.db"), "path"),
        (lambda p: p["files"][0].update(bytes=-1), "manifest"),
        (lambda p: p["files"][0].update(bytes=True), "manifest"),
        (lambda p: p["files"][0].update(sha256="0" * 64), "digest"),
        (lambda p: p["files"].append(dict(p["files"][0])), "manifest"),
        (lambda p: p["files"][0].update(extra="x"), "manifest"),
        (lambda p: p.update(extra="x"), "manifest"),
        (lambda p: p["versions"].update(db_schema=2), "manifest"),
        (lambda p: p.update(created_at="2026-12-03T00:00:00"), "manifest"),
        (lambda p: p.update(created_at="not-a-time"), "manifest"),
    ],
)
def test_invalid_manifest_shapes_are_rejected(tmp_path, mutate, stage):
    snapshot, root = _snapshot(tmp_path)
    write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)
    payload = _read_manifest(root)
    mutate(payload)
    _write_manifest(root, payload)

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)

    assert caught.value.stage == stage
    assert str(tmp_path) not in str(caught.value)


@pytest.mark.parametrize(
    ("bytes_value", "sha256"),
    [
        (1, None),
        (None, "0" * 64),
    ],
)
def test_size_or_digest_declaration_mismatch_is_rejected(tmp_path, bytes_value, sha256):
    snapshot, root = _snapshot(tmp_path)
    write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)
    payload = _read_manifest(root)
    if bytes_value is not None:
        payload["files"][0]["bytes"] = bytes_value
    if sha256 is not None:
        payload["files"][0]["sha256"] = sha256
    _write_manifest(root, payload)

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)

    assert caught.value.stage in {"size", "digest"}


def test_bad_json_is_rejected(tmp_path):
    _snapshot_instance, root = _snapshot(tmp_path)
    _manifest_path(root).write_text("{not-json", encoding="utf-8")

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)

    assert caught.value.stage == "manifest"


def test_symlinked_snapshot_or_manifest_is_rejected(tmp_path):
    snapshot, root = _snapshot(tmp_path)
    write_database_backup_manifest(snapshot, root, created_at=CREATED_AT)
    outside = tmp_path / "outside.db"
    outside.write_bytes(snapshot.path.read_bytes())
    snapshot.path.unlink()
    snapshot.path.symlink_to(outside)

    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)
    assert caught.value.stage == "path"

    snapshot.path.unlink()
    snapshot.path.write_bytes(outside.read_bytes())
    payload = _read_manifest(root)
    replacement = root / "replacement-manifest.json"
    replacement.write_text(json.dumps(payload), encoding="utf-8")
    _manifest_path(root).unlink()
    _manifest_path(root).symlink_to(replacement)
    with pytest.raises(ManifestError) as caught:
        verify_database_backup_manifest(root)
    assert caught.value.stage == "manifest"
