"""Real-file tests for controlled non-core user-file staging.

Every fixture is a real v1 profile created under pytest's temporary directory
(outside the source checkout). Staging must copy only planned non-core regular
files, verify bytes/sha256 on re-read, re-check the source inventory, and clean
up only artifacts it provably created.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations import user_staging
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.user_staging import (
    LIMITATION_EMPTY_DIRECTORIES,
    LIMITATION_SHARED_WORKSPACE,
    StagingError,
    stage_user_files,
)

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


def _set_directories(config: Path, factor: str, strategy: str) -> None:
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(
            "UPDATE app_state SET factor_dir = ?, strategy_dir = ? WHERE id = 1",
            (factor, strategy),
        )


def _write(path: Path, payload: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _destination(tmp_path: Path, name: str = "stage") -> Path:
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True, exist_ok=True)
    return base / name


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _by_path(result) -> dict[str, object]:
    return {item.relative_path: item for item in result.files}


def test_stages_non_core_user_files_and_config_facts(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    _write(config / "strategies" / "beta.py", b"VALUE = 2\n")
    _write(config / "extensions" / "ext.py", b"EXT = True\n")
    _write(config / "consistency_report.json", b"{}")
    _write(config / "strategy_runtimes.json", b"{}")
    model = _write(config / "models" / "weights.bin", bytes(range(256)) * 8)
    source_before = (_tree(config), _tree(data))

    destination = _destination(tmp_path)
    result = stage_user_files(config, data, destination)

    assert (_tree(config), _tree(data)) == source_before
    staged = _by_path(result)
    assert set(staged) == {
        "config/factors/alpha.py",
        "config/strategies/beta.py",
        "config/extensions/ext.py",
        "config/consistency_report.json",
        "config/strategy_runtimes.json",
        "config/models/weights.bin",
    }
    for relative, item in staged.items():
        target = destination / relative
        assert target.read_bytes() == (config / Path(relative).relative_to("config")).read_bytes()
        assert item.sha256 == _digest(target)
        assert item.bytes == target.stat().st_size
    assert model.stat().st_size == staged["config/models/weights.bin"].bytes
    summary = result.summary()
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["scope"] == "user_files_stage"
    assert summary["file_count"] == len(staged)


def test_core_database_and_manifests_are_not_staged(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")

    result = stage_user_files(config, data, _destination(tmp_path))

    roles = {item.role for item in result.files}
    assert "database" not in roles
    assert "config_manifest" not in roles
    assert "data_manifest" not in roles
    destination = _destination(tmp_path)
    assert not (destination / "config" / "quantide.db").exists()
    assert not (destination / "config" / "config_manifest.json").exists()
    assert not (destination / "data_manifest.json").exists()


def test_known_exclusions_are_not_copied(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    _write(config / "logs" / "development.log", b"log")
    _write(config / "samples" / "v1" / "daily.parquet", b"cache")
    _write(config / ".session-key", b"super-secret")
    _write(config / "market-snapshots" / "x.json", b"{}")

    result = stage_user_files(config, data, _destination(tmp_path))

    staged = set(_by_path(result))
    assert "config/factors/alpha.py" in staged
    assert not any("logs" in path for path in staged)
    assert not any("samples" in path for path in staged)
    assert not any("session-key" in path for path in staged)
    assert not any("market-snapshots" in path for path in staged)
    excluded = {item["role"] for item in result.summary()["excluded"]}
    assert {"logs", "installed_samples", "session_key", "market_snapshots"} <= excluded


def test_unresolved_plan_is_refused_before_any_write(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    _write(config / "mystery.bin", b"?")
    destination = _destination(tmp_path)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "plan"
    assert not destination.exists()


def test_existing_destination_is_refused_without_touching_it(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    destination.mkdir()
    marker = _write(destination / "keep.txt", b"keep")

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "destination"
    assert marker.read_bytes() == b"keep"
    assert list(destination.iterdir()) == [marker]


def test_destination_inside_workspace_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = config / "factors" / "stage"

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "destination"
    assert not destination.exists()


def test_destination_inside_source_checkout_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    repo = Path(__file__).resolve().parents[4]
    destination = repo / "should-never-exist-stage"

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "path"
    assert not destination.exists()


def test_source_change_after_planning_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    original = user_staging.plan_profile_inventory
    calls = {"count": 0}

    def mutating(config_home, data_home):
        plan = original(config_home, data_home)
        calls["count"] += 1
        if calls["count"] == 1:
            target.write_bytes(b"VALUE = 2\n")
        return plan

    monkeypatch.setattr(user_staging, "plan_profile_inventory", mutating)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    # A same-inode content change is caught by the source identity/mtime check
    # (or, on coarse-mtime filesystems, by the copied digest).
    assert caught.value.stage in {"source", "content", "recheck"}
    assert not destination.exists()


def test_added_in_scope_file_after_planning_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    original = user_staging.plan_profile_inventory
    calls = {"count": 0}

    def mutating(config_home, data_home):
        plan = original(config_home, data_home)
        calls["count"] += 1
        if calls["count"] == 1:
            _write(config / "factors" / "late.py", b"VALUE = 9\n")
        return plan

    monkeypatch.setattr(user_staging, "plan_profile_inventory", mutating)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "recheck"
    assert not destination.exists()


def test_deleted_in_scope_file_after_planning_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    original = user_staging.plan_profile_inventory
    calls = {"count": 0}

    def mutating(config_home, data_home):
        plan = original(config_home, data_home)
        calls["count"] += 1
        if calls["count"] == 1:
            target.unlink()
        return plan

    monkeypatch.setattr(user_staging, "plan_profile_inventory", mutating)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage in {"copy", "content", "recheck"}
    assert not destination.exists()


def test_copy_failure_cleans_up_only_own_artifacts(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    _write(config / "strategies" / "beta.py", b"VALUE = 2\n")
    destination = _destination(tmp_path)
    real_open_target = user_staging._open_target
    seen = {"count": 0}

    def failing(path):
        seen["count"] += 1
        if seen["count"] == 2:
            raise StagingError("UNKNOWN", "injected", stage="copy")
        return real_open_target(path)

    monkeypatch.setattr(user_staging, "_open_target", failing)

    with pytest.raises(StagingError):
        stage_user_files(config, data, destination)

    assert not destination.exists()


def test_failure_leaves_preexisting_destination_content(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True)
    destination = base / "stage"
    sibling = _write(base / "sibling.txt", b"sibling")
    real_create_root = user_staging._create_root

    def failing(root, created):
        real_create_root(root, created)
        _write(root / "intruder.txt", b"other")
        raise StagingError("UNKNOWN", "injected", stage="copy")

    monkeypatch.setattr(user_staging, "_create_root", failing)

    with pytest.raises(StagingError):
        stage_user_files(config, data, destination)

    assert sibling.read_bytes() == b"sibling"
    # The intruder was not created by us, so cleanup must not delete it.
    assert (destination / "intruder.txt").read_bytes() == b"other"


def test_external_workspace_binary_is_staged(tmp_path):
    config, data = _profile(tmp_path)
    external = (tmp_path / "external-factors").resolve()
    payload = bytes(range(256)) * 4
    _write(external / "factor.bin", payload)
    _set_directories(config, str(external), "")

    result = stage_user_files(config, data, _destination(tmp_path))

    staged = _by_path(result)
    assert staged["user-files/factors/factor.bin"].bytes == len(payload)
    assert staged["user-files/factors/factor.bin"].sha256 == hashlib.sha256(payload).hexdigest()
    target = _destination(tmp_path) / "user-files" / "factors" / "factor.bin"
    assert target.read_bytes() == payload


def test_shared_workspace_is_staged_once_with_limitation(tmp_path):
    config, data = _profile(tmp_path)
    shared = (tmp_path / "shared-ws").resolve()
    _write(shared / "code.py", b"VALUE = 1\n")
    _set_directories(config, str(shared), str(shared))

    result = stage_user_files(config, data, _destination(tmp_path))

    assert [item.relative_path for item in result.files] == ["user-files/factors/code.py"]
    assert LIMITATION_SHARED_WORKSPACE in result.limitations
    assert not (_destination(tmp_path) / "user-files" / "strategies" / "code.py").exists()


def test_empty_directory_limitation_is_reported(tmp_path):
    config, data = _profile(tmp_path)
    (config / "extensions").mkdir()
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")

    result = stage_user_files(config, data, _destination(tmp_path))

    assert LIMITATION_EMPTY_DIRECTORIES in result.limitations
    assert [item.relative_path for item in result.files] == ["config/factors/alpha.py"]


def test_summary_has_no_absolute_paths_or_secrets(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"TOKEN = 'LEAK-ME'\n")
    _write(config / ".session-key", b"super-secret")

    result = stage_user_files(config, data, _destination(tmp_path))

    encoded = json.dumps(result.summary(), ensure_ascii=False)
    assert str(tmp_path) not in encoded
    assert "LEAK-ME" not in encoded
    assert "super-secret" not in encoded
    assert str(config) not in encoded
    assert str(data) not in encoded


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only filename shapes")
@pytest.mark.parametrize(
    "name",
    [
        "CON.py",
        "bad\\name.py",
        "not?portable.bin",
        "COM\u00b9.model",
        "LPT\u00b2",
        "COM1.model",
        "trailing.",
        "trailing ",
    ],
)
def test_windows_ambiguous_relative_path_is_refused(tmp_path, name):
    config, data = _profile(tmp_path)
    _write(config / "factors" / name, b"VALUE = 1\n")
    destination = _destination(tmp_path)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "path"
    assert not destination.exists()


def test_same_bytes_new_inode_source_replacement_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    target = _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    original = user_staging.plan_profile_inventory
    calls = {"count": 0}

    def replacing(config_home, data_home):
        plan = original(config_home, data_home)
        calls["count"] += 1
        if calls["count"] == 1:
            replacement = target.with_name("alpha.replacement")
            replacement.write_bytes(target.read_bytes())
            os.replace(replacement, target)
        return plan

    monkeypatch.setattr(user_staging, "plan_profile_inventory", replacing)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "source"
    assert not destination.exists()


def test_replaced_root_symlink_does_not_delete_moved_files(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True)
    destination = base / "stage"
    moved = base / "stage-moved"
    real_recheck = user_staging._recheck

    def swapping(config_home, data_home, plan):
        # After copies are verified, move the whole tree aside and put a
        # symlink at the old root. The source re-check then fails; cleanup must
        # not follow the link into the moved tree and delete its files.
        os.rename(destination, moved)
        os.symlink(moved, destination)
        _write(config / "factors" / "alpha.py", b"VALUE = 2\n")
        real_recheck(config_home, data_home, plan)

    monkeypatch.setattr(user_staging, "_recheck", swapping)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "recheck"
    assert destination.is_symlink()
    assert (moved / "config" / "factors" / "alpha.py").read_bytes() == b"VALUE = 1\n"


def test_replaced_intermediate_symlink_does_not_delete_moved_files(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True)
    destination = base / "stage"
    moved = destination / "factors-moved"
    real_copy = user_staging._copy_one
    seen = {"count": 0}

    def swapping(item, target, created):
        real_copy(item, target, created)
        seen["count"] += 1
        if seen["count"] == 1:
            intermediate = target.parent
            os.rename(intermediate, moved)
            os.symlink(moved, intermediate)

    monkeypatch.setattr(user_staging, "_copy_one", swapping)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "destination"
    assert (destination / "config" / "factors").is_symlink()
    assert (moved / "alpha.py").read_bytes() == b"VALUE = 1\n"


def test_replaced_root_directory_is_not_deleted(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True)
    destination = base / "stage"
    real_recheck = user_staging._recheck

    def swapping(config_home, data_home, plan):
        os.rename(destination, base / "stage-moved")
        destination.mkdir(mode=0o700)
        _write(config / "factors" / "alpha.py", b"VALUE = 2\n")
        real_recheck(config_home, data_home, plan)

    monkeypatch.setattr(user_staging, "_recheck", swapping)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "recheck"
    assert destination.is_dir()
    assert list(destination.iterdir()) == []
    assert (base / "stage-moved").is_dir()


def test_replaced_intermediate_directory_is_not_deleted(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True)
    destination = base / "stage"
    real_ensure = user_staging._ensure_parents
    seen = {"count": 0}

    def swapping(root, parts, created):
        real_ensure(root, parts, created)
        seen["count"] += 1
        if seen["count"] == 1:
            intermediate = root / parts[0]
            moved = intermediate.with_name(parts[0] + "-moved")
            os.rename(intermediate, moved)
            intermediate.mkdir(mode=0o700)

    monkeypatch.setattr(user_staging, "_ensure_parents", swapping)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "destination"
    # The replacement directory was not created by this run: it must survive,
    # stay empty, and receive nothing from the copy.
    replacement = destination / "config"
    assert replacement.is_dir()
    assert list(replacement.iterdir()) == []
    assert (destination / "config-moved").is_dir()


def _swap_during_recheck(monkeypatch, action):
    """Run ``action(destination)`` just before the real source re-check passes."""
    real_recheck = user_staging._recheck

    def swapping(config_home, data_home, plan):
        action()
        real_recheck(config_home, data_home, plan)

    monkeypatch.setattr(user_staging, "_recheck", swapping)


def test_success_recheck_with_moved_and_replaced_root_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    base = (tmp_path / "dest").resolve()
    base.mkdir(parents=True)
    destination = base / "stage"
    moved = base / "stage-moved"

    def action():
        os.rename(destination, moved)
        destination.mkdir(mode=0o700)

    _swap_during_recheck(monkeypatch, action)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "verify"
    # The replacement was never ours; the moved tree must not be touched.
    assert destination.is_dir()
    assert list(destination.iterdir()) == []
    assert (moved / "config" / "factors" / "alpha.py").read_bytes() == b"VALUE = 1\n"


def test_success_recheck_with_unplanned_root_file_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    intruder = {"path": None}

    def action():
        intruder["path"] = destination / "unplanned.txt"
        intruder["path"].write_bytes(b"stranger")

    _swap_during_recheck(monkeypatch, action)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "verify"
    # The unexpected file is only refused, never read or removed.
    assert intruder["path"].read_bytes() == b"stranger"


def test_success_recheck_with_symlink_in_target_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()

    def action():
        os.symlink(outside, destination / "linked")

    _swap_during_recheck(monkeypatch, action)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "verify"
    assert (destination / "linked").is_symlink()
    assert list(outside.iterdir()) == []


def test_success_recheck_with_changed_target_content_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    staged = destination / "config" / "factors" / "alpha.py"

    def action():
        staged.write_bytes(b"TAMPERED\n")

    _swap_during_recheck(monkeypatch, action)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "verify"


def test_success_recheck_with_same_byte_new_inode_target_is_refused(tmp_path, monkeypatch):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    staged = destination / "config" / "factors" / "alpha.py"

    def action():
        replacement = staged.with_name("alpha.replacement")
        replacement.write_bytes(staged.read_bytes())
        os.replace(replacement, staged)

    _swap_during_recheck(monkeypatch, action)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "verify"


def test_empty_planned_tree_still_succeeds(tmp_path):
    config, data = _profile(tmp_path)
    (config / "factors" / "only-empty").mkdir(parents=True)

    destination = _destination(tmp_path)
    result = stage_user_files(config, data, destination)

    assert result.files == ()
    assert destination.is_dir()
    assert list(destination.iterdir()) == []
    assert result.summary()["file_count"] == 0


def test_mixed_tree_with_empty_subdirectory_reports_limitation(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    (config / "factors" / "empty-nested").mkdir()
    (config / "factors" / "deeper" / "empty").mkdir(parents=True)

    result = stage_user_files(config, data, _destination(tmp_path))

    assert LIMITATION_EMPTY_DIRECTORIES in result.limitations
    assert [item.relative_path for item in result.files] == ["config/factors/alpha.py"]
    assert not (_destination(tmp_path) / "config" / "factors" / "empty-nested").exists()


def test_tree_root_with_only_empty_directory_reports_limitation(tmp_path):
    config, data = _profile(tmp_path)
    (config / "factors" / "only-empty").mkdir(parents=True)

    result = stage_user_files(config, data, _destination(tmp_path))

    assert result.files == ()
    assert LIMITATION_EMPTY_DIRECTORIES in result.limitations


def test_destination_inside_external_workspace_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    external = (tmp_path / "external-factors").resolve()
    external.mkdir()
    _write(external / "alpha.py", b"VALUE = 1\n")
    _set_directories(config, str(external), "")
    destination = external / "stage"

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, destination)

    assert caught.value.stage == "destination"
    assert not destination.exists()


def test_no_manifest_or_extra_files_are_written(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)

    result = stage_user_files(config, data, destination)

    written = {
        item.relative_to(destination).as_posix()
        for item in destination.rglob("*")
        if item.is_file()
    }
    assert written == {item.relative_path for item in result.files}
    assert not any("manifest" in path for path in written)


def test_result_is_independently_rereadable_after_success(tmp_path):
    config, data = _profile(tmp_path)
    payload = b"independent-check\n"
    _write(config / "factors" / "alpha.py", payload)
    destination = _destination(tmp_path)

    result = stage_user_files(config, data, destination)

    item = result.files[0]
    reread = (destination / item.relative_path).read_bytes()
    assert reread == payload
    assert hashlib.sha256(reread).hexdigest() == item.sha256
    assert len(reread) == item.bytes


def test_relative_destination_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "alpha.py", b"VALUE = 1\n")

    with pytest.raises(StagingError) as caught:
        stage_user_files(config, data, "relative/stage")

    assert caught.value.stage == "path"


def test_mismatched_profile_pairing_is_refused(tmp_path):
    config_a, data_a = _profile(tmp_path / "a")
    config_b, _data_b = _profile(tmp_path / "b")
    destination = _destination(tmp_path)

    with pytest.raises(StagingError) as caught:
        stage_user_files(config_b, data_a, destination)

    assert caught.value.stage == "inventory"
    assert not destination.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_unreadable_source_is_refused_and_cleaned(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores POSIX permission bits")
    config, data = _profile(tmp_path)
    blocked = _write(config / "factors" / "alpha.py", b"VALUE = 1\n")
    destination = _destination(tmp_path)
    blocked.chmod(0o000)
    try:
        with pytest.raises(StagingError):
            stage_user_files(config, data, destination)
    finally:
        blocked.chmod(0o600)

    assert not destination.exists()
