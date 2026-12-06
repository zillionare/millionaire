"""Explicit same-directory and split-root v1 profile initialization, on real files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from filelock import FileLock

from quantide.data.schema_guard import StorageState
from quantide.migrations import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
    PROFILE_LOCK_NAME,
    ProfileInitError,
    initialize_v1_profile,
    inspect_production_profile,
)
from quantide.migrations.manifests import ManifestError

ROOT = Path(__file__).resolve().parents[4]


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(item.relative_to(directory)): item.read_bytes()
        for item in sorted(directory.rglob("*"))
        if item.is_file()
    }


def _inspect(directory: Path):
    return _inspect_roots(directory, directory)


def _inspect_roots(config_home: Path, data_home: Path):
    return inspect_production_profile(
        config_home / DATABASE_FILE_NAME,
        config_manifest_path=config_home / CONFIG_MANIFEST_NAME,
        data_manifest_path=data_home / DATA_MANIFEST_NAME,
        config_dir=config_home,
        data_home=data_home,
    )


def test_creates_the_three_fixed_files_and_is_strictly_current(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()

    result = initialize_v1_profile(directory, app_version="0.6.0")

    assert result.created is True
    assert result.directory == directory
    assert result.db_path == directory / "quantide.db"
    assert result.config_manifest_path == directory / "config_manifest.json"
    assert result.data_manifest_path == directory / "data_manifest.json"
    assert result.inspection.state is StorageState.CURRENT
    assert result.inspection.checksums_verified is True

    assert _inspect(directory).state is StorageState.CURRENT
    names = sorted(item.name for item in directory.iterdir() if item.is_file())
    if os.name == "nt":
        assert [name for name in names if name != PROFILE_LOCK_NAME] == sorted(
            [DATABASE_FILE_NAME, CONFIG_MANIFEST_NAME, DATA_MANIFEST_NAME]
        )
    else:
        assert names == sorted(
            [
                DATABASE_FILE_NAME,
                CONFIG_MANIFEST_NAME,
                DATA_MANIFEST_NAME,
                PROFILE_LOCK_NAME,
            ]
        )


def test_second_call_is_byte_stable_and_does_not_rewrite(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    first = initialize_v1_profile(directory, app_version="0.6.0")
    assert first.created is True
    before = _snapshot(directory)

    second = initialize_v1_profile(directory, app_version="0.6.0")

    assert second.created is False
    assert second.inspection.state is StorageState.CURRENT
    assert _snapshot(directory) == before


def test_refuses_an_existing_unversioned_database_without_writing(
    tmp_path: Path,
) -> None:
    import sqlite3

    directory = tmp_path / "profile"
    directory.mkdir()
    legacy = directory / DATABASE_FILE_NAME
    connection = sqlite3.connect(legacy)
    try:
        connection.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO accounts DEFAULT VALUES")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(directory)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.stage == "precheck"
    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    assert _snapshot(directory) == before
    assert not (directory / CONFIG_MANIFEST_NAME).exists()
    assert not (directory / DATA_MANIFEST_NAME).exists()


def test_refuses_unknown_directory_content_without_writing(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    (directory / "notes.txt").write_text("user data", encoding="utf-8")
    before = _snapshot(directory)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.stage == "freshness"
    assert _snapshot(directory) == before
    assert not (directory / DATABASE_FILE_NAME).exists()


def test_refuses_an_existing_partial_profile_without_writing(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    initialize_v1_profile(directory)
    (directory / DATA_MANIFEST_NAME).unlink()
    before = _snapshot(directory)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.state is not StorageState.CURRENT
    assert caught.value.stage == "precheck"
    assert _snapshot(directory) == before


def test_refuses_missing_directory_and_source_checkout(tmp_path: Path) -> None:
    with pytest.raises(ProfileInitError) as missing:
        initialize_v1_profile(tmp_path / "does-not-exist")
    assert missing.value.stage == "path"

    source_target = ROOT / ".should-not-initialize-profile"
    with pytest.raises(ProfileInitError) as in_source:
        initialize_v1_profile(source_target)
    assert in_source.value.stage == "path"
    assert "源码树" in in_source.value.detail
    assert not source_target.exists()


def test_own_empty_lock_file_is_scaffolding_not_user_data(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    (directory / PROFILE_LOCK_NAME).touch()

    result = initialize_v1_profile(directory)

    assert result.created is True
    assert result.inspection.state is StorageState.CURRENT


def test_a_nonempty_lock_named_file_is_not_accepted_as_scaffolding(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    (directory / PROFILE_LOCK_NAME).write_text("not ours", encoding="utf-8")
    before = _snapshot(directory)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.stage == "freshness"
    assert _snapshot(directory) == before


def test_last_publish_failure_leaves_a_non_current_half_built_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.initialize as initialize_module

    directory = tmp_path / "profile"
    directory.mkdir()
    foreign = directory / "concurrent.txt"

    def failing_data_manifest(
        path: Path,
        *,
        app_version: str | None = None,
        profile_id: str | None = None,
    ) -> Path:
        del app_version, profile_id
        foreign.write_text("written by another process", encoding="utf-8")
        raise ManifestError(StorageState.UNKNOWN, "injected publish failure")

    monkeypatch.setattr(initialize_module, "create_data_manifest", failing_data_manifest)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.stage == "data_manifest"
    assert (directory / DATABASE_FILE_NAME).is_file()
    assert (directory / CONFIG_MANIFEST_NAME).is_file()
    assert not (directory / DATA_MANIFEST_NAME).exists()
    assert foreign.read_text(encoding="utf-8") == "written by another process"
    assert _inspect(directory).state is not StorageState.CURRENT

    monkeypatch.undo()
    with pytest.raises(ProfileInitError) as retry:
        initialize_v1_profile(directory)
    assert retry.value.stage == "precheck"
    assert foreign.is_file()


def test_refuses_an_empty_database_file_without_writing(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    (directory / DATABASE_FILE_NAME).touch()
    before = _snapshot(directory)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.stage == "precheck"
    assert caught.value.state is StorageState.EMPTY
    assert _snapshot(directory) == before
    assert not (directory / CONFIG_MANIFEST_NAME).exists()


def test_refuses_a_newer_database_without_writing(tmp_path: Path) -> None:
    import sqlite3

    directory = tmp_path / "profile"
    directory.mkdir()
    initialize_v1_profile(directory)
    newer = directory / DATABASE_FILE_NAME
    connection = sqlite3.connect(newer)
    try:
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (2, 'v2_future', 'sha256:future', '2027-01-01T00:00:00+08:00', '0.7.0')"
        )
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(directory)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(directory)

    assert caught.value.stage == "precheck"
    assert caught.value.state is StorageState.DATABASE_NEWER
    assert _snapshot(directory) == before


def test_lock_timeout_reports_the_lock_stage(tmp_path: Path) -> None:
    directory = tmp_path / "profile"
    directory.mkdir()
    held = FileLock(str(directory / PROFILE_LOCK_NAME), timeout=5)
    held.acquire()
    try:
        with pytest.raises(ProfileInitError) as caught:
            initialize_v1_profile(directory, lock_timeout=0.1)
    finally:
        held.release()

    assert caught.value.stage == "lock"
    assert "锁" in caught.value.detail
    assert not (directory / DATABASE_FILE_NAME).exists()


def _worker_path() -> Path:
    return Path(__file__).with_name("_profile_init_worker.py")


def _wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {path.name}")
        time.sleep(0.01)


def _start_worker(
    mode: str, config: Path, data: Path | None, *extra: Path
) -> subprocess.Popen[str]:
    data_arg = "-" if data is None else str(data)
    return subprocess.Popen(
        [
            sys.executable,
            str(_worker_path()),
            mode,
            str(config),
            data_arg,
            *(str(item) for item in extra),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _separate_roots(tmp_path: Path) -> tuple[Path, Path]:
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir(parents=True)
    data_home.mkdir()
    return config_home, data_home


def test_separate_roots_place_each_file_in_its_real_home(tmp_path: Path) -> None:
    config_home, data_home = _separate_roots(tmp_path)

    result = initialize_v1_profile(config_home, data_home=data_home, app_version="0.6.0")

    assert result.created is True
    assert result.directory == config_home
    assert result.data_home == data_home
    assert result.db_path == config_home / DATABASE_FILE_NAME
    assert result.config_manifest_path == config_home / CONFIG_MANIFEST_NAME
    assert result.data_manifest_path == data_home / DATA_MANIFEST_NAME
    assert result.inspection.state is StorageState.CURRENT
    assert result.inspection.checksums_verified is True

    config_names = sorted(item.name for item in config_home.iterdir())
    data_names = sorted(item.name for item in data_home.iterdir())
    if os.name == "nt":
        assert [name for name in config_names if name != PROFILE_LOCK_NAME] == sorted(
            [DATABASE_FILE_NAME, CONFIG_MANIFEST_NAME]
        )
        assert [name for name in data_names if name != PROFILE_LOCK_NAME] == [DATA_MANIFEST_NAME]
    else:
        assert config_names == sorted([DATABASE_FILE_NAME, CONFIG_MANIFEST_NAME, PROFILE_LOCK_NAME])
        assert data_names == sorted([DATA_MANIFEST_NAME, PROFILE_LOCK_NAME])
    assert _inspect_roots(config_home, data_home).state is StorageState.CURRENT


def test_separate_roots_rerun_is_byte_stable_across_both_homes(
    tmp_path: Path,
) -> None:
    config_home, data_home = _separate_roots(tmp_path)
    first = initialize_v1_profile(config_home, data_home=data_home)
    assert first.created is True
    config_before = _snapshot(config_home)
    data_before = _snapshot(data_home)

    second = initialize_v1_profile(config_home, data_home=data_home)

    assert second.created is False
    assert second.inspection.state is StorageState.CURRENT
    assert _snapshot(config_home) == config_before
    assert _snapshot(data_home) == data_before


@pytest.mark.parametrize("dirty", ["config", "data"])
def test_unknown_content_in_either_root_refuses_both_sides(tmp_path: Path, dirty: str) -> None:
    config_home, data_home = _separate_roots(tmp_path)
    target = config_home if dirty == "config" else data_home
    (target / "notes.txt").write_text("user data", encoding="utf-8")
    config_before = _snapshot(config_home)
    data_before = _snapshot(data_home)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(config_home, data_home=data_home)

    assert caught.value.stage == "freshness"
    assert _snapshot(config_home) == config_before
    assert _snapshot(data_home) == data_before
    assert not (config_home / DATABASE_FILE_NAME).exists()
    assert not (config_home / CONFIG_MANIFEST_NAME).exists()
    assert not (data_home / DATA_MANIFEST_NAME).exists()


@pytest.mark.parametrize("shape", ["nested", "same-as-file"])
def test_rejects_unsafe_root_shapes(tmp_path: Path, shape: str) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    inner = outer / "inner"
    inner.mkdir()

    with pytest.raises(ProfileInitError) as caught:
        if shape == "nested":
            initialize_v1_profile(outer, data_home=inner)
        else:
            not_a_dir = outer / "file"
            not_a_dir.write_text("x", encoding="utf-8")
            initialize_v1_profile(outer, data_home=not_a_dir)

    assert caught.value.stage == "path"
    assert not (outer / DATABASE_FILE_NAME).exists()


def test_cross_directory_failure_leaves_a_non_current_half_built_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.initialize as initialize_module

    config_home, data_home = _separate_roots(tmp_path)
    foreign = data_home / "concurrent.txt"

    def failing_data_manifest(
        path: Path,
        *,
        app_version: str | None = None,
        profile_id: str | None = None,
    ) -> Path:
        del app_version, profile_id
        foreign.write_text("written by another process", encoding="utf-8")
        raise ManifestError(StorageState.UNKNOWN, "injected publish failure")

    monkeypatch.setattr(initialize_module, "create_data_manifest", failing_data_manifest)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(config_home, data_home=data_home)

    assert caught.value.stage == "data_manifest"
    assert (config_home / DATABASE_FILE_NAME).is_file()
    assert (config_home / CONFIG_MANIFEST_NAME).is_file()
    assert not (data_home / DATA_MANIFEST_NAME).exists()
    assert foreign.read_text(encoding="utf-8") == "written by another process"
    assert _inspect_roots(config_home, data_home).state is not StorageState.CURRENT

    monkeypatch.undo()
    with pytest.raises(ProfileInitError) as retry:
        initialize_v1_profile(config_home, data_home=data_home)
    assert retry.value.stage == "precheck"
    assert foreign.is_file()


def test_two_processes_initialize_one_profile_only_once(tmp_path: Path) -> None:
    config_home, data_home = _separate_roots(tmp_path)
    start = tmp_path / "start"
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    workers = [
        _start_worker("init", config_home, data_home, result, start) for result in (first, second)
    ]
    start.touch()
    for worker in workers:
        assert worker.wait(timeout=120) == 0
    payloads = [json.loads(result.read_text()) for result in (first, second)]

    created = [payload for payload in payloads if payload["created"] is True]
    others = [payload for payload in payloads if payload["created"] is not True]
    assert len(created) == 1, payloads
    assert len(others) == 1, payloads
    assert created[0]["state"] == "CURRENT"
    assert created[0]["checksums_verified"] is True
    # The loser must either see the finished profile or fail closed; it may
    # never report a second creation or a partial CURRENT. A pre-lock read can
    # also catch the winner's transient staging file as unknown content.
    if others[0]["state"] == "CURRENT":
        assert others[0]["checksums_verified"] is True
    else:
        assert others[0]["stage"] in {"precheck", "freshness", "lock"}, payloads

    assert _inspect_roots(config_home, data_home).state is StorageState.CURRENT
    config_names = sorted(item.name for item in config_home.iterdir())
    data_names = sorted(item.name for item in data_home.iterdir())
    if os.name == "nt":
        assert [name for name in config_names if name != PROFILE_LOCK_NAME] == sorted(
            [DATABASE_FILE_NAME, CONFIG_MANIFEST_NAME]
        )
        assert [name for name in data_names if name != PROFILE_LOCK_NAME] == [DATA_MANIFEST_NAME]
    else:
        assert config_names == sorted([DATABASE_FILE_NAME, CONFIG_MANIFEST_NAME, PROFILE_LOCK_NAME])
        assert data_names == sorted([DATA_MANIFEST_NAME, PROFILE_LOCK_NAME])


def test_shared_data_home_cannot_be_taken_over_by_another_config(
    tmp_path: Path,
) -> None:
    config_a = tmp_path / "config-a"
    config_b = tmp_path / "config-b"
    shared_data = tmp_path / "shared-data"
    for directory in (config_a, config_b, shared_data):
        directory.mkdir()
    start = tmp_path / "start"
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    workers = [
        _start_worker("init", config_a, shared_data, first, start),
        _start_worker("init", config_b, shared_data, second, start),
    ]
    start.touch()
    for worker in workers:
        assert worker.wait(timeout=120) == 0
    payloads = [json.loads(result.read_text()) for result in (first, second)]

    created = [payload for payload in payloads if payload["created"] is True]
    refused = [payload for payload in payloads if payload["created"] is not True]
    assert len(created) == 1, payloads
    assert len(refused) == 1, payloads
    assert refused[0]["stage"] in {"precheck", "freshness"}, payloads

    first_payload = json.loads(first.read_text())
    winner_config = config_a if first_payload["created"] is True else config_b
    loser_config = config_b if winner_config == config_a else config_a
    assert (winner_config / DATABASE_FILE_NAME).is_file()
    assert (winner_config / CONFIG_MANIFEST_NAME).is_file()
    assert not (loser_config / DATABASE_FILE_NAME).exists()
    assert not (loser_config / CONFIG_MANIFEST_NAME).exists()
    assert not (loser_config / DATA_MANIFEST_NAME).exists()

    data_manifest = shared_data / DATA_MANIFEST_NAME
    before = data_manifest.read_bytes()
    assert _inspect_roots(winner_config, shared_data).state is StorageState.CURRENT

    with pytest.raises(ProfileInitError) as retry:
        initialize_v1_profile(loser_config, data_home=shared_data)
    assert retry.value.stage == "precheck"
    assert data_manifest.read_bytes() == before


def test_a_held_lock_blocks_a_second_config_from_the_shared_data_home(
    tmp_path: Path,
) -> None:
    config_a = tmp_path / "config-a"
    config_b = tmp_path / "config-b"
    shared_data = tmp_path / "shared-data"
    for directory in (config_a, config_b, shared_data):
        directory.mkdir()
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    holder = _start_worker("hold", config_a, shared_data, ready, release)
    try:
        _wait_for(ready)
        with pytest.raises(ProfileInitError) as caught:
            initialize_v1_profile(config_b, data_home=shared_data, lock_timeout=0.2)
        assert caught.value.stage == "lock"
        assert not (config_b / DATABASE_FILE_NAME).exists()
        assert not (config_b / CONFIG_MANIFEST_NAME).exists()
        assert not (shared_data / DATA_MANIFEST_NAME).exists()
    finally:
        release.touch()
        assert holder.wait(timeout=60) == 0


def test_a_symlinked_lock_path_is_never_followed_or_overwritten(
    tmp_path: Path,
) -> None:
    config_home, data_home = _separate_roots(tmp_path)
    outside = tmp_path / "outside-lock-target"
    outside.write_text("user file", encoding="utf-8")
    link = data_home / PROFILE_LOCK_NAME
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation is unavailable for this account")
    config_before = _snapshot(config_home)
    data_before = _snapshot(data_home)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(config_home, data_home=data_home)

    assert caught.value.stage == "freshness"
    assert _snapshot(config_home) == config_before
    assert _snapshot(data_home) == data_before
    assert outside.read_text(encoding="utf-8") == "user file"
    assert not (config_home / DATABASE_FILE_NAME).exists()


def test_swapped_config_and_data_roots_are_not_an_idempotent_match(
    tmp_path: Path,
) -> None:
    config_home, data_home = _separate_roots(tmp_path)
    initialize_v1_profile(config_home, data_home=data_home)
    config_before = _snapshot(config_home)
    data_before = _snapshot(data_home)

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(data_home, data_home=config_home)

    assert caught.value.stage in {"precheck", "freshness"}
    assert _snapshot(config_home) == config_before
    assert _snapshot(data_home) == data_before


def test_complete_but_cross_paired_profiles_are_refused_both_ways(
    tmp_path: Path,
) -> None:
    config_a, data_a = _separate_roots(tmp_path / "a")
    config_b, data_b = _separate_roots(tmp_path / "b")
    initialize_v1_profile(config_a, data_home=data_a)
    initialize_v1_profile(config_b, data_home=data_b)
    roots = (config_a, data_a, config_b, data_b)
    before = {str(root): _snapshot(root) for root in roots}

    for config_home, data_home in ((config_a, data_b), (config_b, data_a)):
        with pytest.raises(ProfileInitError) as caught:
            initialize_v1_profile(config_home, data_home=data_home)
        assert caught.value.stage not in {"database", "config_manifest", "data_manifest"}
        assert "profile 标识" in caught.value.detail
        assert _inspect_roots(config_home, data_home).state is not StorageState.CURRENT

    assert {str(root): _snapshot(root) for root in roots} == before


def test_missing_or_invalid_profile_id_blocks_idempotent_return(
    tmp_path: Path,
) -> None:
    config_home, data_home = _separate_roots(tmp_path)
    initialize_v1_profile(config_home, data_home=data_home)
    data_manifest = data_home / DATA_MANIFEST_NAME
    data_manifest_bytes = data_manifest.read_bytes()
    original = json.loads(data_manifest_bytes)
    original_id = original["profile_id"]
    config_before = _snapshot(config_home)
    data_before = _snapshot(data_home)

    for mutation in ("missing", "invalid"):
        payload = dict(original)
        if mutation == "missing":
            del payload["profile_id"]
        else:
            payload["profile_id"] = "profile-not-hex"
        data_manifest.write_text(json.dumps(payload), encoding="utf-8")
        tampered = _snapshot(data_home)

        with pytest.raises(ProfileInitError) as caught:
            initialize_v1_profile(config_home, data_home=data_home)

        assert caught.value.stage == "precheck"
        assert "profile 标识" in caught.value.detail
        assert original_id not in caught.value.detail
        assert _snapshot(config_home) == config_before
        assert _snapshot(data_home) == tampered

    data_manifest.write_bytes(data_manifest_bytes)
    assert _snapshot(data_home) == data_before


def test_matched_profile_files_moved_to_new_roots_are_idempotent(
    tmp_path: Path,
) -> None:
    config_home, data_home = _separate_roots(tmp_path / "original")
    initialize_v1_profile(config_home, data_home=data_home)
    moved_config, moved_data = _separate_roots(tmp_path / "moved")
    for name in (DATABASE_FILE_NAME, CONFIG_MANIFEST_NAME):
        (moved_config / name).write_bytes((config_home / name).read_bytes())
    (moved_data / DATA_MANIFEST_NAME).write_bytes((data_home / DATA_MANIFEST_NAME).read_bytes())
    moved_before = (_snapshot(moved_config), _snapshot(moved_data))

    result = initialize_v1_profile(moved_config, data_home=moved_data)

    assert result.created is False
    assert result.inspection.state is StorageState.CURRENT
    assert (_snapshot(moved_config), _snapshot(moved_data)) == moved_before


def test_fresh_install_allows_host_service_logs_but_refuses_unknown_log_files(
    tmp_path: Path,
) -> None:
    """launchd pre-creates logs/service*.log before first boot; arbitrary files still refuse."""
    fresh = tmp_path / "fresh"
    logs = fresh / "logs"
    logs.mkdir(parents=True)
    (logs / "service.log").write_bytes(b"")
    (logs / "service-error.log").write_text("booting\n", encoding="utf-8")

    result = initialize_v1_profile(fresh)

    assert result.created is True
    assert result.inspection.state is StorageState.CURRENT

    dirty = tmp_path / "dirty"
    dirty_logs = dirty / "logs"
    dirty_logs.mkdir(parents=True)
    (dirty_logs / "development.log").write_text("legacy\n", encoding="utf-8")

    with pytest.raises(ProfileInitError) as caught:
        initialize_v1_profile(dirty)

    assert caught.value.stage == "freshness"
