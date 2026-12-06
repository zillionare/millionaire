"""Real-profile tests for candidate bundle assembly and offline verification.

Every fixture is a real paired v1 profile created under pytest's temporary
directory (outside the source checkout). The bundle is verified from its root
alone after the original profile paths have been moved away.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations import backup_bundle
from quantide.migrations.backup_bundle import (
    BundleError,
    BundleVersionError,
    create_profile_bundle,
    verify_profile_bundle,
)
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.user_staging import (
    LIMITATION_EMPTY_DIRECTORIES,
    LIMITATION_SHARED_WORKSPACE,
)
from quantide.service.skill_cli import REGISTRY_FILE_NAME, install_skill

ORACLE = ("p1", "AAPL", 1, 10.0, "order-1")


def _profile(tmp_path: Path) -> tuple[Path, Path]:
    root = (tmp_path / "profile").resolve()
    config = root / "config-home"
    data = root / "data-home"
    config.mkdir(parents=True)
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute("INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) VALUES (?, ?, ?, ?, ?)",
            ORACLE,
        )
    return config, data


def _write(path: Path, payload: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _set_directories(config: Path, factor: str, strategy: str) -> None:
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(
            "UPDATE app_state SET factor_dir = ?, strategy_dir = ? WHERE id = 1",
            (factor, strategy),
        )


def _destination(tmp_path: Path, name: str = "bundle") -> Path:
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True, exist_ok=True)
    return base / name


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _manifest(root: Path) -> dict[str, object]:
    return json.loads((root / "bundle_manifest.json").read_text(encoding="utf-8"))


def _write_manifest(root: Path, payload: dict[str, object]) -> None:
    (root / "bundle_manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _by_path(entries) -> dict[str, object]:
    return {item.path: item for item in entries}


def test_bundle_assembles_core_and_user_files_and_verifies_offline(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    _write(config / "models" / "weights.bin", bytes(range(256)) * 4)
    _write(config / "logs" / "development.log", b"log")
    _write(config / ".session-key", b"super-secret")
    source_before = (_tree(config), _tree(data))

    destination = _destination(tmp_path)
    result = create_profile_bundle(config, data, destination)

    assert (_tree(config), _tree(data)) == source_before
    summary = result.summary()
    assert summary["scope"] == "profile_bundle_candidate"
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["versions"] == {"db_schema": 1, "config": 1, "data_layout": 1}
    core = _by_path(result.core_files)
    user = _by_path(result.user_files)
    assert set(core) == {
        "profile_core/config/quantide.db",
        "profile_core/config/config_manifest.json",
        "profile_core/data_manifest.json",
    }
    assert set(user) == {
        "user_files/config/factors/alpha.py",
        "user_files/config/models/weights.bin",
    }
    assert core["profile_core/config/quantide.db"].origin == "sqlite_backup_snapshot"
    assert core["profile_core/config/config_manifest.json"].origin == "preserved_source_bytes"
    assert (
        user["user_files/config/models/weights.bin"].sha256
        == hashlib.sha256(bytes(range(256)) * 4).hexdigest()
    )
    assert not any("logs" in path for path in user)
    assert not any("session-key" in path for path in user)

    # The original profile is no longer needed for verification.
    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    verified = verify_profile_bundle(destination)
    assert verified.summary()["versions"] == result.summary()["versions"]
    assert {item.path for item in verified.user_files} == set(user)
    encoded = json.dumps(verified.summary(), ensure_ascii=False)
    assert str(tmp_path) not in encoded
    assert "super-secret" not in encoded
    assert "VALUE = 1" not in encoded


def test_bundle_snapshot_keeps_account_rows(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)

    result = create_profile_bundle(config, data, destination)

    database = destination / "profile_core" / "config" / "quantide.db"
    with (
        closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection,
        connection,
    ):
        row = connection.execute(
            "SELECT portfolio_id, asset, side, shares, qtoid FROM orders"
        ).fetchone()
    assert row == ORACLE
    declared = _by_path(result.core_files)["profile_core/config/quantide.db"]
    assert declared.sha256 != _source_database_sha(config / "quantide.db")


def _source_database_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_bundle_records_limitations_and_exclusions(tmp_path):
    config, data = _profile(tmp_path)
    shared = (tmp_path / "shared-ws").resolve()
    _write(shared / "code.py", b"VALUE = 1\n")
    _set_directories(config, str(shared), str(shared))
    (config / "extensions").mkdir()

    destination = _destination(tmp_path)
    result = create_profile_bundle(config, data, destination)

    assert LIMITATION_EMPTY_DIRECTORIES in result.limitations
    # A shared local/external root stages once and is reported.
    assert any(item.category == "duplicate" for item in result.exclusions)
    assert any(
        item.role == "market_data" and item.category == "excluded" for item in result.exclusions
    )
    assert not any(item.category == "unresolved" for item in result.exclusions)

    verified = verify_profile_bundle(destination)
    assert LIMITATION_EMPTY_DIRECTORIES in verified.limitations
    assert any(item.category == "duplicate" for item in verified.exclusions)


def test_bundle_shared_workspace_limitation_is_recorded(tmp_path):
    config, data = _profile(tmp_path)
    shared = (tmp_path / "shared-ws").resolve()
    _write(shared / "code.py", b"VALUE = 1\n")
    _set_directories(config, str(shared), str(shared))

    result = create_profile_bundle(config, data, _destination(tmp_path))

    assert LIMITATION_SHARED_WORKSPACE in result.limitations


def test_existing_destination_is_refused_without_writes(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    destination.mkdir()
    marker = _write(destination / "keep.txt", b"keep")

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "destination"
    assert marker.read_bytes() == b"keep"
    assert list(destination.iterdir()) == [marker]


def test_destination_inside_workspace_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    external = (tmp_path / "external-factors").resolve()
    external.mkdir()
    _write(external / "alpha.py", b"VALUE = 1\n")
    _set_directories(config, str(external), "")
    destination = external / "bundle"

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "destination"
    assert not destination.exists()


def test_destination_inside_source_tree_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    repo = Path(__file__).resolve().parents[4]
    destination = repo / "never-bundle-here"

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "path"
    assert not destination.exists()


def test_relative_destination_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, "relative/bundle")

    assert caught.value.stage == "path"


def test_missing_user_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    (destination / "user_files" / "config" / "factors" / "alpha.py").unlink()

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_extra_user_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    _write(destination / "user_files" / "config" / "factors" / "extra.py", b"extra")

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_extra_top_level_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    _write(destination / "stranger.bin", b"stranger")

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_single_byte_change_in_user_file_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    staged = destination / "user_files" / "config" / "factors" / "alpha.py"
    payload = bytearray(staged.read_bytes())
    payload[0] ^= 0x01
    staged.write_bytes(bytes(payload))

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_single_byte_change_in_core_database_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    database = destination / "profile_core" / "config" / "quantide.db"
    payload = bytearray(database.read_bytes())
    payload[-1] ^= 0x01
    database.write_bytes(bytes(payload))

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_tampered_manifest_hash_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["user_files"][0]["sha256"] = "0" * 64
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_tampered_manifest_field_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["complete_backup"] = True
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_cross_directory_declaration_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["user_files"][0]["path"] = "user_files/../profile_core/config/quantide.db"
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_invalid_limitation_value_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["limitations"] = ["made_up_limitation"]
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_core_version_mismatch_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["versions"]["db_schema"] = 2
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_symlink_in_bundle_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    target = destination / "user_files" / "config" / "factors" / "alpha.py"
    outside = (tmp_path / "outside.py").resolve()
    outside.write_bytes(b"VALUE = 1\n")
    target.unlink()
    os.symlink(outside, target)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_source_change_between_stages_publishes_no_manifest(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    real = backup_bundle._stage_with_ownership
    seen = {"count": 0}

    def wrapping(config_home, data_home, root):
        result, created = real(config_home, data_home, root)
        seen["count"] += 1
        target.write_bytes(b"VALUE = 2\n")
        return result, created

    monkeypatch.setattr(backup_bundle, "_stage_with_ownership", wrapping)

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "source"
    assert not destination.exists()
    assert not (destination / "bundle_manifest.json").exists()


def test_source_database_change_between_stages_publishes_no_manifest(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    real = backup_bundle._stage_with_ownership

    def wrapping(config_home, data_home, root):
        result, created = real(config_home, data_home, root)
        with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
            connection.execute(
                "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) "
                "VALUES ('p1', 'MSFT', 1, 1.0, 'late-order')"
            )
        return result, created

    monkeypatch.setattr(backup_bundle, "_stage_with_ownership", wrapping)

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "source"
    assert not destination.exists()


def test_failure_preserves_foreign_content_and_no_manifest(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)

    def failing(root, payload, created):
        _write(root / "foreign.txt", b"foreign")
        raise BundleError("UNKNOWN", "injected", stage="publish")

    monkeypatch.setattr(backup_bundle, "_publish_bundle_manifest", failing)

    with pytest.raises(BundleError):
        create_profile_bundle(config, data, destination)

    assert (destination / "foreign.txt").read_bytes() == b"foreign"
    assert not (destination / "bundle_manifest.json").exists()
    assert not (destination / "profile_core").exists()
    assert not (destination / "user_files").exists()


def test_bundle_with_only_empty_tree_still_succeeds(tmp_path):
    config, data = _profile(tmp_path)
    (config / "factors" / "only-empty").mkdir(parents=True)

    destination = _destination(tmp_path)
    result = create_profile_bundle(config, data, destination)

    assert result.user_files == ()
    assert destination.is_dir()
    assert (destination / "user_files").is_dir()
    assert list((destination / "user_files").iterdir()) == []
    verify_profile_bundle(destination)


def test_core_independent_contract_still_works(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    from quantide.migrations.profile_backup import verify_profile_backup

    core = verify_profile_backup(destination / "profile_core")
    assert core.db_schema == 1
    assert [item.role for item in core.files] == [
        "database",
        "config_manifest",
        "data_manifest",
    ]


EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
EMPTY_RELATIVE = "user_files/user-files/strategies/__init__.py"


def _profile_with_empty_strategy(tmp_path: Path) -> tuple[Path, Path, Path]:
    config, data = _profile(tmp_path)
    strategies = (tmp_path / "external-strategies").resolve()
    _write(strategies / "__init__.py", b"")
    _set_directories(config, "", str(strategies))
    return config, data, strategies


def test_zero_byte_user_file_round_trips_and_verifies_offline(tmp_path):
    config, data, strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)

    result = create_profile_bundle(config, data, destination)

    declared = _by_path(result.user_files)[EMPTY_RELATIVE]
    assert declared.bytes == 0
    assert declared.sha256 == EMPTY_SHA256
    staged = destination / EMPTY_RELATIVE
    assert staged.is_file()
    assert staged.read_bytes() == b""

    # The original profile and external workspace are no longer needed.
    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(strategies, strategies.with_name("strategies-gone"))

    verified = verify_profile_bundle(destination)
    offline = _by_path(verified.user_files)[EMPTY_RELATIVE]
    assert offline.bytes == 0
    assert offline.sha256 == EMPTY_SHA256
    assert (destination / EMPTY_RELATIVE).read_bytes() == b""


def test_deleting_zero_byte_user_file_is_rejected(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    (destination / EMPTY_RELATIVE).unlink()

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_wrong_digest_for_zero_byte_user_file_is_rejected(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    entry = next(item for item in payload["user_files"] if item["path"] == EMPTY_RELATIVE)
    entry["sha256"] = "0" * 64
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_negative_user_file_size_is_rejected(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    entry = next(item for item in payload["user_files"] if item["path"] == EMPTY_RELATIVE)
    entry["bytes"] = -1
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_boolean_user_file_size_is_rejected(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    entry = next(item for item in payload["user_files"] if item["path"] == EMPTY_RELATIVE)
    entry["bytes"] = True
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_core_file_falsely_reported_as_zero_is_rejected(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["core_files"][0]["bytes"] = 0
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_core_manifest_falsely_reported_as_zero_is_rejected(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    payload = _manifest(destination)
    payload["core_manifest"]["bytes"] = 0
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def _swap_nested_core_manifest(monkeypatch, factory):
    """Replace profile_core/backup_manifest.json right after core creation.

    Injects at the private ``_create_profile_backup_with_ownership`` return
    boundary inside ``backup_bundle`` so the bundle must rely on the receipt
    identities, not a later lstat of the path.
    """
    real = backup_bundle._create_profile_backup_with_ownership

    def wrapping(config_home, data_home, core_root, **kwargs):
        manifest, receipt = real(config_home, data_home, core_root, **kwargs)
        target = Path(core_root) / "backup_manifest.json"
        payload = factory(target.read_bytes())
        swap = target.with_name("swap.tmp")
        swap.write_bytes(payload)
        os.replace(swap, target)
        return manifest, receipt

    monkeypatch.setattr(backup_bundle, "_create_profile_backup_with_ownership", wrapping)


def _assert_no_bundle_marker(destination: Path) -> None:
    assert not (destination / "bundle_manifest.json").exists()


def test_core_manifest_same_bytes_new_inode_is_rejected(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    _swap_nested_core_manifest(monkeypatch, lambda original: original)

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "target"
    _assert_no_bundle_marker(destination)
    # Foreign replacement is preserved byte-for-byte.
    replaced = destination / "profile_core" / "backup_manifest.json"
    assert replaced.is_file()


def test_core_manifest_different_content_is_rejected(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    _swap_nested_core_manifest(monkeypatch, lambda original: b"foreign-not-json")

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "target"
    _assert_no_bundle_marker(destination)
    replaced = destination / "profile_core" / "backup_manifest.json"
    assert replaced.read_bytes() == b"foreign-not-json"


def _swap_core_directory(monkeypatch, swap):
    """Let ``swap`` move/replace a directory right after core creation."""
    real = backup_bundle._create_profile_backup_with_ownership

    def wrapping(config_home, data_home, core_root, **kwargs):
        manifest, receipt = real(config_home, data_home, core_root, **kwargs)
        swap(Path(core_root))
        return manifest, receipt

    monkeypatch.setattr(backup_bundle, "_create_profile_backup_with_ownership", wrapping)


def test_core_config_directory_moved_and_replaced_is_rejected(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    moved = {"path": None}

    def swap(core_root):
        config_dir = core_root / "config"
        away = core_root / "config-away"
        os.rename(config_dir, away)
        config_dir.mkdir()
        (config_dir / "foreign.txt").write_bytes(b"foreign")
        moved["path"] = away

    _swap_core_directory(monkeypatch, swap)

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "target"
    _assert_no_bundle_marker(destination)
    # Moved original content and the foreign replacement both survive.
    assert moved["path"].is_dir()
    assert (destination / "profile_core" / "config" / "foreign.txt").read_bytes() == b"foreign"


def test_core_root_moved_and_replaced_is_rejected(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    moved = {"path": None}

    def swap(core_root):
        away = core_root.with_name("profile_core-away")
        os.rename(core_root, away)
        core_root.mkdir()
        (core_root / "foreign.txt").write_bytes(b"foreign")
        moved["path"] = away

    _swap_core_directory(monkeypatch, swap)

    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, destination)

    assert caught.value.stage == "target"
    _assert_no_bundle_marker(destination)
    assert moved["path"].is_dir()
    assert (destination / "profile_core" / "foreign.txt").read_bytes() == b"foreign"


def test_core_handoff_receipt_verifies_offline_after_source_removed(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)

    result = create_profile_bundle(config, data, destination)
    assert result.summary()["scope"] == "profile_bundle_candidate"

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))

    verified = verify_profile_bundle(destination)
    assert [item.role for item in verified.core_files] == [
        "database",
        "config_manifest",
        "data_manifest",
    ]


def _user_entry(payload, path):
    return next(item for item in payload["user_files"] if item["path"] == path)


MODEL_RELATIVE = "user_files/config/models/ref.bin"


def _bundle_with_model(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "models" / "ref.bin", bytes(range(32)))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    return destination


def test_user_file_model_role_changed_to_database_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    payload = _manifest(destination)
    _user_entry(payload, MODEL_RELATIVE)["role"] = "database"
    _write_manifest(destination, payload)

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "path"


def test_user_file_model_role_changed_to_other_user_role_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    payload = _manifest(destination)
    _user_entry(payload, MODEL_RELATIVE)["role"] = "user_factors"
    _write_manifest(destination, payload)

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "path"


def test_user_file_model_role_changed_to_unknown_role_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    payload = _manifest(destination)
    _user_entry(payload, MODEL_RELATIVE)["role"] = "mystery_role"
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_correct_model_role_still_verifies_offline(tmp_path):
    destination = _bundle_with_model(tmp_path)
    verified = verify_profile_bundle(destination)
    entry = _by_path(verified.user_files)[MODEL_RELATIVE]
    assert entry.role == "model_metadata"


def test_user_fact_file_and_tree_roles_are_bound(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "providers" / "registry.json", b'{"providers": []}\n')
    _write(config / "consistency_report.json", b'{"ok": true}\n')
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    verified = _by_path(verify_profile_bundle(destination).user_files)
    assert verified["user_files/config/providers/registry.json"].role == ("provider_registry")
    assert verified["user_files/config/consistency_report.json"].role == ("consistency_report")

    payload = _manifest(destination)
    _user_entry(payload, "user_files/config/providers/registry.json")["role"] = "consistency_report"
    _write_manifest(destination, payload)
    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_external_workspace_role_is_bound(tmp_path):
    config, data = _profile(tmp_path)
    external = (tmp_path / "external-factors").resolve()
    _write(external / "alpha.py", b"VALUE = 1\n")
    _set_directories(config, str(external), "")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    verified = _by_path(verify_profile_bundle(destination).user_files)
    assert verified["user_files/user-files/factors/alpha.py"].role == "user_factors"

    payload = _manifest(destination)
    _user_entry(payload, "user_files/user-files/factors/alpha.py")["role"] = "user_factors_local"
    _write_manifest(destination, payload)
    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_empty_user_file_role_is_still_bound(tmp_path):
    config, data, _strategies = _profile_with_empty_strategy(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    verified = _by_path(verify_profile_bundle(destination).user_files)
    assert verified[EMPTY_RELATIVE].role == "user_strategies"
    assert verified[EMPTY_RELATIVE].bytes == 0

    payload = _manifest(destination)
    _user_entry(payload, EMPTY_RELATIVE)["role"] = "model_metadata"
    _write_manifest(destination, payload)
    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


MARKET_DATA = "data"


def _exclusion(payload, path):
    return next(item for item in payload["excluded"] if item["path"] == path)


def _bundle_with_exclusions(tmp_path, name="bundle"):
    config, data = _profile(tmp_path)
    for directory in ("logs", "samples", "market-snapshots"):
        _write(config / directory / "entry.bin", b"x")
    for filename in (
        "baostock-budget.json",
        ".quantide.pid",
        ".session-key",
        ".session-key.lock",
        "quantide.initialize.lock",
    ):
        _write(config / filename, b"super-secret" if filename == ".session-key" else b"x")
    destination = _destination(tmp_path, name)
    create_profile_bundle(config, data, destination)
    return destination


def _reject_exclusion(destination, mutate, base):
    payload = copy.deepcopy(base)
    mutate(payload)
    _write_manifest(destination, payload)
    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)
    assert caught.value.stage == "manifest"


def test_unknown_exclusion_reason_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)
    _reject_exclusion(
        destination,
        lambda payload: _exclusion(payload, "config/logs").__setitem__("reason", "mystery_reason"),
        base,
    )


def test_missing_required_market_data_exclusion_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)
    _reject_exclusion(
        destination,
        lambda payload: payload.__setitem__(
            "excluded",
            [item for item in payload["excluded"] if item["path"] != MARKET_DATA],
        ),
        base,
    )


def test_duplicate_market_data_exclusion_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)

    def duplicate(payload):
        payload["excluded"].append(dict(_exclusion(payload, MARKET_DATA)))

    _reject_exclusion(destination, duplicate, base)


def test_wrong_exclusion_role_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)
    _reject_exclusion(
        destination,
        lambda payload: _exclusion(payload, "config/logs").__setitem__("role", "installed_samples"),
        base,
    )


def test_wrong_exclusion_category_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)
    _reject_exclusion(
        destination,
        lambda payload: _exclusion(payload, "config/logs").__setitem__("category", "duplicate"),
        base,
    )


def test_wrong_exclusion_path_for_known_role_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)
    _reject_exclusion(
        destination,
        lambda payload: _exclusion(payload, "config/logs").__setitem__(
            "path", "config/logs/nested.log"
        ),
        base,
    )


def test_scrambled_market_data_exclusion_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)

    _reject_exclusion(
        destination,
        lambda payload: _exclusion(payload, MARKET_DATA).__setitem__("role", "market_data_extra"),
        base,
    )
    _reject_exclusion(
        destination,
        lambda payload: _exclusion(payload, MARKET_DATA).__setitem__("path", "data/current"),
        base,
    )


def test_duplicate_exclusion_entry_is_rejected(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)

    def duplicate(payload):
        payload["excluded"].append(dict(_exclusion(payload, "config/logs")))

    _reject_exclusion(destination, duplicate, base)


def _shared_workspace(tmp_path):
    config, data = _profile(tmp_path)
    shared = (tmp_path / "shared-ws").resolve()
    _write(shared / "code.py", b"VALUE = 1\n")
    _set_directories(config, str(shared), str(shared))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    return destination, shared


def test_exclusion_conflicting_with_included_file_is_rejected(tmp_path):
    destination, _shared = _shared_workspace(tmp_path)
    base = _manifest(destination)
    # The shared root was staged under the owning ``user_factors`` role; move
    # that file under the duplicated ``user-files/strategies`` root so it
    # contradicts the recorded duplicate exclusion.
    moved = destination / "user_files" / "user-files" / "strategies" / "code.py"
    source = destination / "user_files" / "user-files" / "factors" / "code.py"
    moved.parent.mkdir(parents=True)
    os.rename(source, moved)
    (source.parent).rmdir()

    def conflict(payload):
        entry = _user_entry(payload, "user_files/user-files/factors/code.py")
        entry["path"] = "user_files/user-files/strategies/code.py"
        entry["role"] = "user_strategies"

    _reject_exclusion(destination, conflict, base)


def test_shared_workspace_limitation_must_match_duplicate_exclusion(tmp_path):
    destination, _shared = _shared_workspace(tmp_path)

    verified = verify_profile_bundle(destination)
    assert LIMITATION_SHARED_WORKSPACE in verified.limitations
    assert any(item.category == "duplicate" for item in verified.exclusions)

    base = _manifest(destination)
    # Dropping the duplicate exclusion while keeping the limitation is refused.
    _reject_exclusion(
        destination,
        lambda payload: payload.__setitem__(
            "excluded",
            [item for item in payload["excluded"] if item["category"] != "duplicate"],
        ),
        base,
    )


def test_shared_limitation_without_duplicate_exclusion_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "models" / "ref.bin", bytes(range(16)))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    base = _manifest(destination)

    def add_limitation(payload):
        payload["limitations"].append(LIMITATION_SHARED_WORKSPACE)

    _reject_exclusion(destination, add_limitation, base)


def test_legitimate_exclusions_verify_after_source_removed(tmp_path):
    config, data = _profile(tmp_path)
    for directory in ("logs", "samples", "market-snapshots"):
        _write(config / directory / "entry.bin", b"x")
    for filename in (
        "baostock-budget.json",
        ".quantide.pid",
        ".session-key",
        ".session-key.lock",
        "quantide.initialize.lock",
    ):
        _write(config / filename, b"super-secret" if filename == ".session-key" else b"x")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    verified = verify_profile_bundle(destination)

    pairs = {(item.role, item.path, item.reason, item.category) for item in verified.exclusions}
    assert pairs == {
        ("market_data", MARKET_DATA, "default_excluded_market_data", "excluded"),
        ("logs", "config/logs", "logs", "excluded"),
        ("installed_samples", "config/samples", "rebuildable_cache", "excluded"),
        ("market_snapshots", "config/market-snapshots", "rebuildable_cache", "excluded"),
        ("baostock_budget", "config/baostock-budget.json", "ephemeral_state", "excluded"),
        ("pid_file", "config/.quantide.pid", "lock", "excluded"),
        ("session_key", "config/.session-key", "secret", "excluded"),
        ("session_key_lock", "config/.session-key.lock", "lock", "excluded"),
        ("profile_lock", "config/quantide.initialize.lock", "lock", "excluded"),
    }
    assert verified.summary()["complete_backup"] is False
    assert verified.summary()["restore_ready"] is False


def test_empty_profile_exclusion_set_verifies_offline(tmp_path):
    config, data = _profile(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    verified = verify_profile_bundle(destination)

    assert [item.path for item in verified.exclusions].count(MARKET_DATA) == 1
    assert all(item.category == "excluded" for item in verified.exclusions)


def test_shared_workspace_bundle_verifies_offline(tmp_path):
    destination, shared = _shared_workspace(tmp_path)
    os.rename(shared, shared.with_name("shared-gone"))

    verified = verify_profile_bundle(destination)
    assert LIMITATION_SHARED_WORKSPACE in verified.limitations
    assert ("user_strategies", "user-files/strategies", "duplicate_source", "duplicate") in {
        (item.role, item.path, item.reason, item.category) for item in verified.exclusions
    }


def _empty_shared_workspace(tmp_path):
    config, data = _profile(tmp_path)
    shared = (tmp_path / "empty-shared").resolve()
    shared.mkdir()
    _set_directories(config, str(shared), str(shared))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    return destination, shared


def test_empty_shared_workspace_verifies_offline(tmp_path):
    destination, shared = _empty_shared_workspace(tmp_path)
    os.rename(shared, shared.with_name("empty-shared-gone"))

    verified = verify_profile_bundle(destination)
    assert verified.user_files == ()
    assert LIMITATION_SHARED_WORKSPACE in verified.limitations
    assert [item.role for item in verified.exclusions if item.category == "duplicate"] == [
        "user_strategies"
    ]


def _duplicate_entry(payload):
    return next(item for item in payload["excluded"] if item["category"] == "duplicate")


def test_workspace_layout_facts_are_recorded_and_verifiable(tmp_path):
    config, data = _profile(tmp_path)
    external = (tmp_path / "external-strategies").resolve()
    _write(external / "only.py", b"VALUE = 1\n")
    (config / "factors").mkdir()
    _set_directories(config, str((config / "factors").resolve()), str(external))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(external, external.with_name("external-gone"))
    verified = verify_profile_bundle(destination)

    assert [(item.name, item.kind) for item in verified.workspaces] == [
        ("factors", "local"),
        ("strategies", "external"),
    ]
    assert verified.summary()["workspaces"] == [
        {"name": "factors", "kind": "local"},
        {"name": "strategies", "kind": "external"},
    ]


def test_empty_external_workspace_records_external_fact(tmp_path):
    config, data = _profile(tmp_path)
    empty = (tmp_path / "empty-external").resolve()
    empty.mkdir()
    _set_directories(config, str(empty), "")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(empty, empty.with_name("empty-gone"))
    verified = verify_profile_bundle(destination)

    assert verified.user_files == ()
    assert [(item.name, item.kind) for item in verified.workspaces] == [
        ("factors", "external"),
        ("strategies", "implicit"),
    ]


def test_bundle_without_workspace_facts_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    del payload["workspaces"]
    _write_manifest(destination, payload)

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"


def test_bundle_without_profile_layout_fact_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    del payload["profile_layout"]
    _write_manifest(destination, payload)

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"


def test_unknown_profile_layout_fact_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    payload["profile_layout"] = "side_by_side"
    _write_manifest(destination, payload)

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"


def test_old_bundle_version_is_rejected(tmp_path):
    config, data = _profile(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    payload["bundle_version"] = 2
    _write_manifest(destination, payload)

    with pytest.raises(BundleVersionError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"


def test_future_storage_version_is_a_distinct_version_refusal(tmp_path):
    config, data = _profile(tmp_path)
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    payload["versions"]["db_schema"] = 99
    _write_manifest(destination, payload)

    with pytest.raises(BundleVersionError) as caught:
        verify_profile_bundle(destination)

    assert isinstance(caught.value, BundleError)
    assert caught.value.stage == "manifest"


def test_shared_layout_fact_without_limitation_is_rejected(tmp_path):
    destination, _shared = _shared_workspace(tmp_path)
    base = _manifest(destination)

    def flip(payload):
        for item in payload["workspaces"]:
            if item["name"] == "strategies":
                item["kind"] = "external"

    _reject_exclusion(destination, flip, base)


def test_mixed_empty_external_and_local_verifies_offline(tmp_path):
    """Empty external and empty explicit-local roots pass the shared semantics."""
    config, data = _profile(tmp_path)
    empty_external = (tmp_path / "empty-external").resolve()
    empty_external.mkdir()
    (config / "strategies").mkdir()
    _set_directories(config, str(empty_external), str((config / "strategies").resolve()))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(empty_external, empty_external.with_name("empty-gone"))
    verified = verify_profile_bundle(destination)

    assert [(item.name, item.kind) for item in verified.workspaces] == [
        ("factors", "external"),
        ("strategies", "local"),
    ]
    assert verified.user_files == ()


def test_manifest_only_external_to_implicit_is_rejected(tmp_path):
    """A non-empty factor setting relabelled implicit is refused at verification.

    Uses the real empty-external factor + retained local copy bundle; only the
    package JSON changes. Verification reads the snapshot's non-empty setting
    and refuses before any restore sandbox exists.
    """
    config, data = _profile(tmp_path)
    empty = (tmp_path / "empty-external").resolve()
    empty.mkdir()
    _write(config / "factors" / "local.py", b"FACTOR_LOCAL\n")
    _set_directories(config, str(empty), "")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    assert payload["workspaces"][0] == {"name": "factors", "kind": "external"}
    payload["workspaces"][0]["kind"] = "implicit"
    _write_manifest(destination, payload)
    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(empty, empty.with_name("empty-gone"))

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"
    message = str(caught.value)
    assert str(tmp_path) not in message and "empty-external" not in message


def test_manifest_only_external_to_local_with_retained_copy_is_rejected(tmp_path):
    """An external workspace with a retained copy relabelled local is refused."""
    config, data = _profile(tmp_path)
    empty = (tmp_path / "empty-external").resolve()
    empty.mkdir()
    _write(config / "factors" / "local.py", b"FACTOR_LOCAL\n")
    _set_directories(config, str(empty), "")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    payload = _manifest(destination)
    payload["workspaces"][0]["kind"] = "local"
    _write_manifest(destination, payload)
    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(empty, empty.with_name("empty-gone"))

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"
    assert str(tmp_path) not in str(caught.value)


def test_empty_root_with_only_setting_contradiction_is_rejected(tmp_path):
    """An empty directory with no role clue is decided by its snapshot setting.

    The factor root is empty, so only the non-empty setting distinguishes
    external from implicit. Relabelling it implicit must still be refused.
    """
    config, data = _profile(tmp_path)
    empty = (tmp_path / "empty-only").resolve()
    empty.mkdir()
    _set_directories(config, str(empty), "")
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    assert _manifest(destination)["workspaces"][0] == {
        "name": "factors",
        "kind": "external",
    }
    payload = _manifest(destination)
    payload["workspaces"][0]["kind"] = "implicit"
    _write_manifest(destination, payload)
    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(empty, empty.with_name("empty-gone"))

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)

    assert caught.value.stage == "manifest"


def test_marking_both_sides_as_duplicate_is_rejected(tmp_path):
    destination, _shared = _empty_shared_workspace(tmp_path)
    base = _manifest(destination)

    def both(payload):
        payload["excluded"].append(
            {
                "role": "user_factors",
                "path": "user-files/factors",
                "reason": "duplicate_source",
                "category": "duplicate",
            }
        )

    _reject_exclusion(destination, both, base)


def test_marking_only_the_claiming_side_as_duplicate_is_rejected(tmp_path):
    destination, _shared = _empty_shared_workspace(tmp_path)
    base = _manifest(destination)

    def relabel(payload):
        item = _duplicate_entry(payload)
        item["role"] = "user_factors"
        item["path"] = "user-files/factors"

    _reject_exclusion(destination, relabel, base)


def test_duplicate_role_matching_a_staged_file_is_rejected(tmp_path):
    destination, _shared = _empty_shared_workspace(tmp_path)
    payload = _manifest(destination)
    data = b"VALUE = 1\n"
    target = destination / "user_files" / "config" / "strategies" / "local.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    payload["user_files"].append(
        {
            "path": "user_files/config/strategies/local.py",
            "role": "user_strategies",
            "origin": "staged_source_bytes",
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    )
    _write_manifest(destination, payload)

    with pytest.raises(BundleError):
        verify_profile_bundle(destination)


def test_exclusion_diagnostics_do_not_echo_source_paths_or_user_data(tmp_path):
    destination = _bundle_with_exclusions(tmp_path)
    base = _manifest(destination)
    payload = copy.deepcopy(base)
    _exclusion(payload, "config/logs")["reason"] = "mystery_reason"
    _write_manifest(destination, payload)

    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)
    message = str(caught.value)
    assert str(tmp_path) not in message
    assert "super-secret" not in message
    assert "mystery_reason" not in message


REGISTRY_EXCLUSION = (
    "skill_targets",
    "config/skill-targets.json",
    "local_target_registry",
    "excluded",
)


def test_real_skill_registry_allows_bundle_and_verifies_offline(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "models" / "weights.bin", bytes(range(64)))
    _write(config / "providers" / "registry.json", b'{"providers": []}\n')
    external = (tmp_path / "external-factors").resolve()
    _write(external / "alpha.py", b"VALUE = 1\n")
    _set_directories(config, str(external), "")

    agent_root = (tmp_path / "agent-root").resolve()
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    payload, code = install_skill(agent_root)
    assert code == 0
    assert payload["ok"] is True
    registry = config / REGISTRY_FILE_NAME
    assert registry.is_file()

    sibling = agent_root / "third-party-skill"
    sibling.mkdir()
    (sibling / "SKILL.md").write_bytes(b"---\nname: third-party\n---\n")
    registry_before = registry.read_bytes()
    listing_before = sorted(item.name for item in agent_root.iterdir())
    sibling_before = (sibling / "SKILL.md").read_bytes()

    destination = _destination(tmp_path)
    result = create_profile_bundle(config, data, destination)

    pairs = {(item.role, item.path, item.reason, item.category) for item in result.exclusions}
    assert REGISTRY_EXCLUSION in pairs
    assert not (destination / "user_files" / "config" / REGISTRY_FILE_NAME).exists()

    manifest_text = (destination / "bundle_manifest.json").read_text(encoding="utf-8")
    summary_text = json.dumps(result.summary(), ensure_ascii=False)
    for forbidden in (str(agent_root), str(tmp_path), str(external)):
        assert forbidden not in manifest_text
        assert forbidden not in summary_text

    assert registry.read_bytes() == registry_before
    assert sorted(item.name for item in agent_root.iterdir()) == listing_before
    assert (sibling / "SKILL.md").read_bytes() == sibling_before
    assert result.summary()["complete_backup"] is False
    assert result.summary()["restore_ready"] is False

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(external, external.with_name("external-gone"))
    os.rename(agent_root, agent_root.with_name("agent-root-gone"))
    verified = verify_profile_bundle(destination)
    assert REGISTRY_EXCLUSION in {
        (item.role, item.path, item.reason, item.category) for item in verified.exclusions
    }


def _bundle_with_flat_registry(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / REGISTRY_FILE_NAME, b'{"schema_version": "1.0", "targets": []}')
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)
    return destination


def test_registry_exclusion_scrambled_variants_are_rejected(tmp_path):
    destination = _bundle_with_flat_registry(tmp_path)
    base = _manifest(destination)

    def entry(payload):
        return _exclusion(payload, "config/skill-targets.json")

    _reject_exclusion(
        destination,
        lambda payload: entry(payload).__setitem__("role", "skill_targets_extra"),
        base,
    )
    _reject_exclusion(
        destination,
        lambda payload: entry(payload).__setitem__("reason", "mystery_reason"),
        base,
    )
    _reject_exclusion(
        destination,
        lambda payload: entry(payload).__setitem__("path", "config/skill-targets.json.bak"),
        base,
    )
    _reject_exclusion(
        destination,
        lambda payload: entry(payload).__setitem__("category", "duplicate"),
        base,
    )


def test_same_named_registry_directory_refuses_bundle(tmp_path):
    config, data = _profile(tmp_path)
    (config / REGISTRY_FILE_NAME).mkdir()
    destination = _destination(tmp_path)

    with pytest.raises(BundleError):
        create_profile_bundle(config, data, destination)

    assert not (destination / "bundle_manifest.json").exists()


def test_unknown_config_file_still_refuses_bundle(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "mystery-export.json", b"{}")
    destination = _destination(tmp_path)

    with pytest.raises(BundleError):
        create_profile_bundle(config, data, destination)

    assert not (destination / "bundle_manifest.json").exists()


MODEL_BASE = "user_files/config/models/ref.bin"


def _rename_declared(destination, payload, new_relative):
    """Rename the single declared model file to ``new_relative`` on disk + manifest."""
    entry = _user_entry(payload, MODEL_BASE)
    old_path = destination / MODEL_BASE
    new_path = destination / new_relative
    try:
        new_path.parent.mkdir(parents=True, exist_ok=True)
        os.rename(old_path, new_path)
    except OSError:
        if os.name != "nt":
            raise
    entry["path"] = new_relative
    return entry


def _reject_manifest_path(destination, mutate, base):
    payload = copy.deepcopy(base)
    mutate(payload)
    _write_manifest(destination, payload)
    with pytest.raises(BundleError) as caught:
        verify_profile_bundle(destination)
    assert caught.value.stage == "path"


@pytest.mark.parametrize(
    "leaf",
    ["ref?.bin", "CON", "LPT\u00b2", "COM1.model", "trailing.", "trailing ", "a\\b"],
)
def test_nonportable_declared_user_path_is_rejected_before_reading(tmp_path, leaf):
    destination = _bundle_with_model(tmp_path)
    base = _manifest(destination)

    def mutate(payload):
        _rename_declared(destination, payload, f"user_files/config/models/{leaf}")

    _reject_manifest_path(destination, mutate, base)


def test_colon_in_declared_user_path_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    base = _manifest(destination)

    def mutate(payload):
        _user_entry(payload, MODEL_BASE)["path"] = "user_files/config/models/re:f.bin"

    _reject_manifest_path(destination, mutate, base)


def test_casefold_duplicate_declared_path_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    base = _manifest(destination)

    def mutate(payload):
        twin = dict(_user_entry(payload, MODEL_BASE))
        twin["path"] = "user_files/config/models/REF.bin"
        payload["user_files"].append(twin)

    _reject_manifest_path(destination, mutate, base)


def test_directory_prefix_alias_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    base = _manifest(destination)

    def mutate(payload):
        entry = _user_entry(payload, MODEL_BASE)
        entry["path"] = "user_files/config/models/Sub/ref.bin"
        twin = dict(entry)
        twin["path"] = "user_files/config/models/sub/ref.bin"
        payload["user_files"].append(twin)

    _reject_manifest_path(destination, mutate, base)


def test_file_directory_alias_is_rejected(tmp_path):
    destination = _bundle_with_model(tmp_path)
    base = _manifest(destination)

    def mutate(payload):
        entry = _user_entry(payload, MODEL_BASE)
        entry["path"] = "user_files/config/models/thing"
        nested = dict(entry)
        nested["path"] = "user_files/config/models/thing/inner.bin"
        payload["user_files"].append(nested)

    _reject_manifest_path(destination, mutate, base)


def test_portable_module_matches_writer_rules():
    from quantide.migrations.portable_paths import conflict_problem, path_problem

    for bad in ("a?b", "CON", "LPT\u00b2", "COM1.model", "x.", "x ", "a\\b", "a:b"):
        assert path_problem(f"config/models/{bad}") is not None, bad
    for good in ("config/models/ref.bin", "user-files/factors/alpha.py", "a/b/c"):
        assert path_problem(good) is None, good
    assert path_problem("/abs/path") is not None
    assert path_problem("C:/drive") is not None
    assert conflict_problem(["a/b", "a/B"]) == "case"
    assert conflict_problem(["a/b", "a/b/c"]) == "alias"
    assert conflict_problem(["a/b", "a/c"]) is None


def test_portable_bundle_still_verifies_after_source_removed(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "models" / "ref.bin", bytes(range(128)))
    external = (tmp_path / "external-strategies").resolve()
    _write(external / "__init__.py", b"")
    _set_directories(config, "", str(external))
    destination = _destination(tmp_path)
    create_profile_bundle(config, data, destination)

    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    os.rename(external, external.with_name("external-gone"))

    verified = verify_profile_bundle(destination)
    by_path = _by_path(verified.user_files)
    assert by_path["user_files/config/models/ref.bin"].role == "model_metadata"
    assert by_path["user_files/config/models/ref.bin"].bytes == 128
    assert by_path["user_files/user-files/strategies/__init__.py"].bytes == 0
    assert verified.summary()["complete_backup"] is False
    assert verified.summary()["restore_ready"] is False
