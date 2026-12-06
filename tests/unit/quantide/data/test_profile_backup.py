"""Real-file tests for the controlled three-file profile backup.

Every fixture is created under pytest's temporary directory. No real profile,
home directory or service is touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from quantide.migrations.backup import SnapshotError, snapshot_stopped_database
from quantide.migrations.backup_manifest import ManifestError
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.profile_backup import (
    BACKUP_MANIFEST_NAME,
    CONFIG_MANIFEST_RELATIVE_PATH,
    DATA_MANIFEST_RELATIVE_PATH,
    DATABASE_RELATIVE_PATH,
    PROFILE_BACKUP_FILES,
    ProfileBackupError,
    create_profile_backup,
    verify_profile_backup,
)
from scripts.artifact_paths import ROOT

CREATED_AT = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)
ORACLE = ("p1", "AAPL", 1, 10.0, "order-1")


def _profile(tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config-home"
    data = tmp_path / "data-home"
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute("INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) VALUES (?, ?, ?, ?, ?)",
            ORACLE,
        )
    return config, data


def _target(tmp_path: Path) -> Path:
    return tmp_path / "backup-root"


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _manifest(root: Path) -> dict[str, object]:
    return json.loads((root / BACKUP_MANIFEST_NAME).read_text(encoding="utf-8"))


def _write_manifest(root: Path, payload: dict[str, object]) -> None:
    (root / BACKUP_MANIFEST_NAME).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_successful_backup_is_read_only_verifiable_and_source_is_unchanged(tmp_path):
    config, data = _profile(tmp_path)
    before = (_tree(config), _tree(data))

    manifest = create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)

    root = _target(tmp_path)
    assert manifest.root == root.resolve()
    assert manifest.db_schema == 1
    assert manifest.config_version == 1
    assert manifest.data_layout_version == 1
    payload = _manifest(root)
    assert payload["backup_version"] == 1
    assert payload["scope"] == "profile_core"
    assert payload["complete_backup"] is False
    assert payload["restore_ready"] is False
    assert payload["includes"] == {
        "database": True,
        "config_manifest": True,
        "data_manifest": True,
        "config_files": False,
        "market_data": False,
        "user_files": False,
    }
    assert [entry["path"] for entry in payload["files"]] == list(PROFILE_BACKUP_FILES)
    assert [entry["role"] for entry in payload["files"]] == [
        "database",
        "config_manifest",
        "data_manifest",
    ]

    for relative in PROFILE_BACKUP_FILES:
        assert (root / relative).is_file()

    with closing(
        sqlite3.connect(
            f"{(root / DATABASE_RELATIVE_PATH).as_uri()}?mode=ro&immutable=1",
            uri=True,
        )
    ) as connection:
        assert connection.execute(
            "SELECT portfolio_id, asset, side, shares, qtoid FROM orders"
        ).fetchall() == [ORACLE]
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

    assert (root / CONFIG_MANIFEST_RELATIVE_PATH).read_bytes() == (
        config / "config_manifest.json"
    ).read_bytes()
    assert (root / DATA_MANIFEST_RELATIVE_PATH).read_bytes() == (
        data / "data_manifest.json"
    ).read_bytes()

    tree_before = _tree(root)
    verified = verify_profile_backup(root)
    assert verified.files == manifest.files
    assert verified.created_at == "2026-12-03T00:00:00Z"
    assert _tree(root) == tree_before
    assert (_tree(config), _tree(data)) == before

    if os.name != "nt":
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        assert stat.S_IMODE((root / "config").stat().st_mode) == 0o700
        for relative in PROFILE_BACKUP_FILES + (BACKUP_MANIFEST_NAME,):
            assert stat.S_IMODE((root / relative).stat().st_mode) == 0o600


def test_existing_target_is_refused_without_touching_it(tmp_path):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    target.mkdir()
    marker = target / "keep.txt"
    marker.write_text("user data", encoding="utf-8")

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    assert marker.read_text(encoding="utf-8") == "user data"
    assert sorted(item.name for item in target.iterdir()) == ["keep.txt"]


@pytest.mark.parametrize("relation", ["inside-config", "inside-data", "equal-config"])
def test_target_may_not_be_inside_a_source_root(tmp_path, relation):
    config, data = _profile(tmp_path)
    target = {
        "inside-config": config / "backup",
        "inside-data": data / "backup",
        "equal-config": config,
    }[relation]

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    if relation != "equal-config":
        assert not target.exists()


def test_target_inside_checkout_or_symlink_alias_is_refused(tmp_path):
    config, data = _profile(tmp_path)

    direct = ROOT / "profile-backup-must-not-exist"
    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, direct, created_at=CREATED_AT)
    assert caught.value.stage == "path"
    assert not direct.exists()

    alias = tmp_path / "checkout-alias"
    alias.symlink_to(ROOT, target_is_directory=True)
    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, alias / "backup", created_at=CREATED_AT)
    assert caught.value.stage == "path"


def test_source_symlink_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    alias = tmp_path / "config-alias"
    alias.symlink_to(config, target_is_directory=True)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(alias, data, _target(tmp_path), created_at=CREATED_AT)

    assert caught.value.stage == "path"
    assert not _target(tmp_path).exists()


def test_mismatched_config_and_data_pairing_is_refused(tmp_path):
    config_a, data_a = _profile(tmp_path / "a")
    config_b, _data_b = _profile(tmp_path / "b")

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config_b, data_a, _target(tmp_path), created_at=CREATED_AT)

    assert caught.value.stage == "source"
    assert not _target(tmp_path).exists()


def test_source_database_with_sidecar_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    (config / "quantide.db-journal").write_bytes(b"leftover")

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)

    assert caught.value.stage == "source"
    assert not _target(tmp_path).exists()


def test_source_manifest_change_during_backup_leaves_no_complete_manifest(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._publish_bytes
    calls = {"count": 0}

    def mutate_source(destination, payload, *args, **kwargs):
        calls["count"] += 1
        result = original(destination, payload, *args, **kwargs)
        if calls["count"] == 2:
            (data / "data_manifest.json").write_bytes(b'{"changed": true}')
        return result

    monkeypatch.setattr(module, "_publish_bytes", mutate_source)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)

    assert caught.value.stage == "source"
    assert not (_target(tmp_path) / BACKUP_MANIFEST_NAME).exists()


def test_injected_manifest_publish_failure_leaves_no_completion_marker(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    def fail(*args, **kwargs):
        del args, kwargs
        raise ManifestError(module.StorageState.UNKNOWN, "injected", stage="publish")

    monkeypatch.setattr(module, "_publish_manifest_bytes", fail)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "publish"
    assert not target.exists()


def test_injected_manifest_publish_failure_after_staging_keeps_target_clean(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._publish_exclusive

    def fail_on_manifest(destination, data_bytes, *, kind):
        if kind == "备份清单":
            raise ManifestError(module.StorageState.UNKNOWN, "injected", stage="publish")
        return original(destination, data_bytes, kind=kind)

    monkeypatch.setattr(module, "_publish_exclusive", fail_on_manifest)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "publish"
    assert not target.exists()


def test_injected_snapshot_failure_cleans_only_created_files(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    def fail(*args, **kwargs):
        del args, kwargs
        raise SnapshotError(module.StorageState.UNKNOWN, "injected", stage="snapshot")

    monkeypatch.setattr(module, "_snapshot_stopped_database_with_identity", fail)

    with pytest.raises(SnapshotError):
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert not target.exists()


def test_racing_foreign_file_in_target_is_not_deleted(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._publish_bytes
    foreign = {"path": None}

    def add_foreign(destination, payload, *args, **kwargs):
        result = original(destination, payload, *args, **kwargs)
        if foreign["path"] is None:
            foreign["path"] = target / "someone-else.txt"
            foreign["path"].write_text("keep", encoding="utf-8")
        return result

    monkeypatch.setattr(module, "_publish_bytes", add_foreign)
    monkeypatch.setattr(
        module,
        "_inspect_backup_profile",
        lambda _root, *, stage: (_ for _ in ()).throw(
            module.ProfileBackupError(module.StorageState.UNKNOWN, "injected", stage=stage)
        ),
    )

    with pytest.raises(ProfileBackupError):
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert not (target / BACKUP_MANIFEST_NAME).exists()
    assert foreign["path"].read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    ("mutate", "stage"),
    [
        (lambda p: p.update(complete_backup=True), "manifest"),
        (lambda p: p.update(restore_ready=True), "manifest"),
        (lambda p: p.update(scope="full_profile"), "manifest"),
        (lambda p: p["includes"].update(user_files=True), "manifest"),
        (lambda p: p["includes"].update(user_files=0), "manifest"),
        (lambda p: p["files"][0].update(path="../escape.db"), "path"),
        (lambda p: p["files"][0].update(path="/abs/quantide.db"), "path"),
        (lambda p: p["files"][0].update(role="config_manifest"), "manifest"),
        (lambda p: p["files"][0].update(sha256="0" * 64), "digest"),
        (lambda p: p["files"][0].update(bytes=1), "size"),
        (lambda p: p["files"][0].update(extra="x"), "manifest"),
        (lambda p: p["versions"].update(config=2), "manifest"),
        (lambda p: p["versions"].update(db_schema=True), "manifest"),
    ],
)
def test_invalid_manifest_declarations_are_rejected(tmp_path, mutate, stage):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    payload = _manifest(_target(tmp_path))
    mutate(payload)
    _write_manifest(_target(tmp_path), payload)

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(_target(tmp_path))

    assert caught.value.stage == stage
    assert str(tmp_path) not in str(caught.value)


def test_tampered_manifest_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    path = _target(tmp_path) / CONFIG_MANIFEST_RELATIVE_PATH
    data_bytes = path.read_bytes()
    path.write_bytes(data_bytes[:-1] + bytes([data_bytes[-1] ^ 1]))

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(_target(tmp_path))

    assert caught.value.stage in {"digest", "content"}


def test_tampered_snapshot_byte_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    path = _target(tmp_path) / DATABASE_RELATIVE_PATH
    data_bytes = path.read_bytes()
    path.write_bytes(data_bytes[:-1] + bytes([data_bytes[-1] ^ 1]))

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(_target(tmp_path))

    assert caught.value.stage in {"digest", "content", "size"}


def test_missing_backup_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    (_target(tmp_path) / DATA_MANIFEST_RELATIVE_PATH).unlink()

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(_target(tmp_path))

    assert caught.value.stage == "missing"


def test_missing_completion_manifest_is_not_a_backup(tmp_path):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    (_target(tmp_path) / BACKUP_MANIFEST_NAME).unlink()

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(_target(tmp_path))

    assert caught.value.stage == "manifest"


def test_symlinked_backup_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    root = _target(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_bytes((root / DATA_MANIFEST_RELATIVE_PATH).read_bytes())
    (root / DATA_MANIFEST_RELATIVE_PATH).unlink()
    (root / DATA_MANIFEST_RELATIVE_PATH).symlink_to(outside)

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(root)

    assert caught.value.stage == "path"


def test_verification_of_a_real_single_snapshot_is_not_treated_as_profile(
    tmp_path,
):
    config, _data = _profile(tmp_path)
    single = tmp_path / "single"
    (single / "config").mkdir(parents=True)
    snapshot_stopped_database(config / "quantide.db", single / DATABASE_RELATIVE_PATH)

    with pytest.raises(ProfileBackupError) as caught:
        verify_profile_backup(single)

    assert caught.value.stage == "manifest"


def test_backup_manifest_does_not_claim_a_restorable_full_backup(tmp_path):
    config, data = _profile(tmp_path)
    manifest = create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    payload = _manifest(_target(tmp_path))

    assert payload["complete_backup"] is False
    assert payload["restore_ready"] is False
    assert payload["includes"]["config_files"] is False
    assert payload["includes"]["market_data"] is False
    assert payload["includes"]["user_files"] is False
    assert manifest.files[0].role == "database"


def test_manifest_records_the_actual_published_bytes(tmp_path):
    config, data = _profile(tmp_path)
    create_profile_backup(config, data, _target(tmp_path), created_at=CREATED_AT)
    root = _target(tmp_path)
    payload = _manifest(root)
    declared = {entry["path"]: entry for entry in payload["files"]}

    for relative in (
        CONFIG_MANIFEST_RELATIVE_PATH,
        DATA_MANIFEST_RELATIVE_PATH,
    ):
        content = (root / relative).read_bytes()
        assert declared[relative]["bytes"] == len(content)
        assert declared[relative]["sha256"] == hashlib.sha256(content).hexdigest()

    snapshot = (root / DATABASE_RELATIVE_PATH).read_bytes()
    assert declared[DATABASE_RELATIVE_PATH]["bytes"] == len(snapshot)
    assert declared[DATABASE_RELATIVE_PATH]["sha256"] == hashlib.sha256(snapshot).hexdigest()


def test_same_directory_profile_is_supported(tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    initialize_v1_profile(root, app_version="0.6.0")
    target = tmp_path / "backup-root"

    manifest = create_profile_backup(root, root, target, reason="upgrade", created_at=CREATED_AT)

    assert manifest.reason == "upgrade"
    assert verify_profile_backup(target).files == manifest.files
    assert (target / DATA_MANIFEST_RELATIVE_PATH).read_bytes() == (
        root / "data_manifest.json"
    ).read_bytes()


def test_invalid_reason_is_refused_before_creating_the_target(tmp_path):
    config, data = _profile(tmp_path)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(
            config, data, _target(tmp_path), reason="other", created_at=CREATED_AT
        )

    assert caught.value.stage == "manifest"
    assert not _target(tmp_path).exists()


def test_source_database_change_during_backup_leaves_no_completion_marker(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._publish_bytes
    calls = {"count": 0}

    def mutate_database(destination, payload, *args, **kwargs):
        result = original(destination, payload, *args, **kwargs)
        calls["count"] += 1
        if calls["count"] == 2:
            info = (config / "quantide.db").stat()
            os.utime(
                config / "quantide.db",
                ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000),
            )
        return result

    monkeypatch.setattr(module, "_publish_bytes", mutate_database)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "source"
    assert not (target / BACKUP_MANIFEST_NAME).exists()


def test_source_sidecar_during_backup_leaves_sidecar_and_no_completion_marker(
    tmp_path, monkeypatch
):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._publish_bytes
    calls = {"count": 0}
    sidecar = config / "quantide.db-wal"

    def add_sidecar(destination, payload, *args, **kwargs):
        result = original(destination, payload, *args, **kwargs)
        calls["count"] += 1
        if calls["count"] == 2:
            sidecar.write_bytes(b"not really wal")
        return result

    monkeypatch.setattr(module, "_publish_bytes", add_sidecar)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "source"
    assert not (target / BACKUP_MANIFEST_NAME).exists()
    assert sidecar.read_bytes() == b"not really wal"


def test_dangling_symlink_target_is_refused_and_preserved(tmp_path):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    target.symlink_to(tmp_path / "missing", target_is_directory=True)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    assert target.is_symlink()
    assert not (tmp_path / "missing").exists()


def test_missing_target_parent_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    destination = tmp_path / "missing-parent" / "backup-root"

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, destination, created_at=CREATED_AT)

    assert caught.value.stage == "path"
    assert not destination.exists()


def test_racing_config_directory_is_refused_without_deleting_it(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._make_directory

    def race(path):
        path.mkdir()
        (path / "foreign.txt").write_text("keep", encoding="utf-8")
        return original(path)

    monkeypatch.setattr(module, "_make_directory", race)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    assert (target / "config" / "foreign.txt").read_text(encoding="utf-8") == "keep"
    assert not (target / BACKUP_MANIFEST_NAME).exists()


def test_racing_completion_manifest_is_not_overwritten(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    original = module._publish_bytes
    calls = {"count": 0}
    foreign = {"path": None}

    def race(destination, payload, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 3:
            foreign["path"] = target / BACKUP_MANIFEST_NAME
            foreign["path"].write_text("not ours", encoding="utf-8")
        return original(destination, payload, *args, **kwargs)

    monkeypatch.setattr(module, "_publish_bytes", race)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    assert foreign["path"].read_text(encoding="utf-8") == "not ours"


def test_private_creation_return_receipt_tracks_only_created_components(tmp_path):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    manifest, receipt = module._create_profile_backup_with_ownership(
        config, data, target, created_at=CREATED_AT
    )

    # The public three-file contract still verifies unchanged.
    verified = verify_profile_backup(target)
    assert [item.role for item in verified.files] == [
        "database",
        "config_manifest",
        "data_manifest",
    ]
    assert verified.db_schema == 1
    assert manifest.db_schema == verified.db_schema

    # Every recorded directory is one this run created, with creation identity.
    assert {item.path for item in receipt.directories} == {
        target,
        target / "config",
    }
    for item in receipt.directories:
        info = os.lstat(item.path)
        assert stat.S_ISDIR(info.st_mode)
        assert (info.st_dev, info.st_ino) == (item.device, item.inode)

    # Every recorded file is one this run created/published, with its real digest.
    expected = {
        target / DATABASE_RELATIVE_PATH,
        target / CONFIG_MANIFEST_RELATIVE_PATH,
        target / DATA_MANIFEST_RELATIVE_PATH,
        target / BACKUP_MANIFEST_NAME,
    }
    recorded = {item.path: item for item in receipt.files}
    assert set(recorded) == expected
    for path, item in recorded.items():
        info = os.lstat(path)
        assert stat.S_ISREG(info.st_mode)
        assert (info.st_dev, info.st_ino) == (item.device, item.inode)
        assert item.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()

    # Replace one artifact with a same-name, same-bytes file that has a new inode.
    replaced = target / BACKUP_MANIFEST_NAME
    original = recorded[replaced]
    replacement = replaced.with_name("replacement.tmp")
    replacement.write_bytes(replaced.read_bytes())
    os.replace(replacement, replaced)
    new_info = os.lstat(replaced)
    assert (new_info.st_dev, new_info.st_ino) != (original.device, original.inode)

    # The return-time receipt is a frozen creation record: it still holds the
    # original identity, so it cannot prove ownership of the replacement file.
    still = {item.path: item for item in receipt.files}[replaced]
    assert (still.device, still.inode) == (original.device, original.inode)
    assert still.sha256 == original.sha256


def _swap_database_at_boundary(monkeypatch, module, payload_factory):
    real = module._snapshot_stopped_database_with_identity
    captured: dict[str, bytes] = {}

    def wrapping(source, destination):
        snapshot, identity = real(source, destination)
        database = Path(destination)
        payload = payload_factory(database.read_bytes())
        captured["payload"] = payload
        swap = database.with_name("swap.tmp")
        swap.write_bytes(payload)
        os.replace(swap, database)
        return snapshot, identity

    monkeypatch.setattr(module, "_snapshot_stopped_database_with_identity", wrapping)
    return captured


def test_core_rejects_database_replaced_with_same_bytes_new_inode(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    captured = _swap_database_at_boundary(monkeypatch, module, lambda original: original)

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    database = target / DATABASE_RELATIVE_PATH
    assert database.is_file()
    assert database.read_bytes() == captured["payload"]
    assert not (target / BACKUP_MANIFEST_NAME).exists()


def test_core_rejects_database_replaced_with_different_content(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    captured = _swap_database_at_boundary(
        monkeypatch, module, lambda original: b"foreign-not-a-database"
    )

    with pytest.raises(ProfileBackupError) as caught:
        create_profile_backup(config, data, target, created_at=CREATED_AT)

    assert caught.value.stage == "target"
    database = target / DATABASE_RELATIVE_PATH
    assert database.is_file()
    assert database.read_bytes() == captured["payload"]
    assert not (target / BACKUP_MANIFEST_NAME).exists()


def test_database_receipt_matches_publish_identity(tmp_path):
    config, data = _profile(tmp_path)
    target = _target(tmp_path)
    import quantide.migrations.profile_backup as module

    manifest, receipt = module._create_profile_backup_with_ownership(
        config, data, target, created_at=CREATED_AT
    )

    database = target / DATABASE_RELATIVE_PATH
    recorded = {item.path: item for item in receipt.files}[database]
    info = os.lstat(database)
    assert (recorded.device, recorded.inode) == (info.st_dev, info.st_ino)
    assert recorded.sha256 == manifest.files[0].sha256
    verify_profile_backup(target)
