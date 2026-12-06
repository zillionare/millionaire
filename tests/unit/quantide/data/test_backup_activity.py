"""The read-only stop probe and the real exclusive hold, on real lock files."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from filelock import FileLock

from quantide.data.schema_guard import StorageState
from quantide.migrations.activity import (
    ActivityState,
    ProfileActivityError,
    exclusive_profile,
    inspect_profile_activity,
    probe_lock,
)


def _lock(path: Path) -> FileLock:
    lock = FileLock(str(path), timeout=0)
    lock.acquire()
    return lock


def _snapshot(directory: Path) -> dict[str, tuple[int | str, str]]:
    snapshot: dict[str, tuple[int | str, str]] = {}
    for item in sorted(directory.rglob("*")):
        key = str(item.relative_to(directory))
        if item.is_symlink():
            snapshot[key] = ("link", str(item.readlink()))
        elif item.is_file():
            info = item.stat()
            try:
                digest = hashlib.sha256(item.read_bytes()).hexdigest()
            except PermissionError:
                if os.name != "nt":
                    raise
                snapshot[key] = ("locked", f"{info.st_size}:{info.st_mtime_ns}")
            else:
                snapshot[key] = (info.st_size, digest)
        else:
            snapshot[key] = ("dir", "")
    return snapshot


def test_probe_missing_lock_is_free_and_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "quantide.initialize.lock"

    assert probe_lock(path) is False
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_probe_free_existing_lock_does_not_change_its_bytes(tmp_path: Path) -> None:
    path = tmp_path / "quantide.initialize.lock"
    path.write_bytes(b"")
    before = path.read_bytes()

    assert probe_lock(path) is False
    assert path.read_bytes() == before


def test_probe_reports_a_real_filelock_as_held(tmp_path: Path) -> None:
    path = tmp_path / "quantide.initialize.lock"
    path.write_bytes(b"")
    lock = _lock(path)
    try:
        assert probe_lock(path) is True
    finally:
        lock.release()

    assert probe_lock(path) is False


def test_probe_reports_symlink_and_non_regular_as_unknown(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"")
    link = tmp_path / "quantide.initialize.lock"
    link.symlink_to(target)
    assert probe_lock(link) is None

    directory = tmp_path / "quantide.migrate.lock"
    directory.mkdir()
    assert probe_lock(directory) is None


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    config = tmp_path / "config"
    data = tmp_path / "data"
    config.mkdir()
    data.mkdir()
    return config, data


def test_inspect_stopped_when_nothing_holds_a_lock(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)

    activity = inspect_profile_activity(config, data)

    assert activity.state is ActivityState.STOPPED
    assert activity.stopped is True
    assert activity.held == ()


def test_inspect_running_when_the_app_instance_lock_is_held(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    lock = _lock(config / ".quantide.pid.lock")
    try:
        activity = inspect_profile_activity(config, data)
    finally:
        lock.release()

    assert activity.state is ActivityState.RUNNING
    assert "service" in activity.held


def test_inspect_initializing_for_config_and_separate_data_locks(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    config_lock = _lock(config / "quantide.initialize.lock")
    try:
        assert inspect_profile_activity(config, data).state is ActivityState.INITIALIZING
    finally:
        config_lock.release()

    data_lock = _lock(data / "quantide.initialize.lock")
    try:
        activity = inspect_profile_activity(config, data)
        assert activity.state is ActivityState.INITIALIZING
        assert "initialization_data" in activity.held
    finally:
        data_lock.release()


def test_inspect_migrating_when_the_migration_lock_is_held(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    lock = _lock(config / "quantide.migrate.lock")
    try:
        activity = inspect_profile_activity(config, data)
    finally:
        lock.release()

    assert activity.state is ActivityState.MIGRATING
    assert "migration" in activity.held


def test_inspect_unknown_when_a_lock_path_cannot_be_classified(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    (config / "quantide.initialize.lock").symlink_to(config / "missing")

    activity = inspect_profile_activity(config, data)

    assert activity.state is ActivityState.UNKNOWN
    assert "initialization" in activity.unknown


def test_exclusive_hold_creates_only_the_empty_init_scaffold_and_removes_it(
    tmp_path: Path,
) -> None:
    config, data = _roots(tmp_path)
    before = _snapshot(tmp_path)

    with exclusive_profile(config, data) as activity:
        assert activity.state is ActivityState.STOPPED
        scaffold = config / "quantide.initialize.lock"
        assert scaffold.is_file()
        assert scaffold.stat().st_size == 0
        # A second starter sees the held initialization lock.
        assert probe_lock(scaffold) is True

    assert _snapshot(tmp_path) == before
    assert inspect_profile_activity(config, data).state is ActivityState.STOPPED


def test_exclusive_hold_keeps_an_existing_lock_file_byte_identical(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    scaffold = config / "quantide.initialize.lock"
    scaffold.write_bytes(b"")
    before = _snapshot(tmp_path)

    with exclusive_profile(config, data):
        assert scaffold.is_file()
        assert probe_lock(scaffold) is True

    assert _snapshot(tmp_path) == before
    assert scaffold.read_bytes() == b""


def test_exclusive_hold_blocks_the_real_startup_guard(tmp_path: Path) -> None:
    from quantide.migrations.initialize import initialize_v1_profile
    from quantide.migrations.startup import StartupStorageError, inspect_startup_profile

    config = tmp_path / "profile"
    config.mkdir()
    initialize_v1_profile(config)
    # The guard fails closed on the held initialization lock instead of opening
    # the database.
    with exclusive_profile(config, config):
        with pytest.raises(StartupStorageError) as caught:
            inspect_startup_profile(config, db_path=config / "quantide.db")
    assert caught.value.state is StorageState.LOCKED


def test_exclusive_hold_refuses_a_held_instance_lock_without_writing(
    tmp_path: Path,
) -> None:
    config, data = _roots(tmp_path)
    lock = _lock(config / ".quantide.pid.lock")
    before = _snapshot(tmp_path)
    try:
        with pytest.raises(ProfileActivityError) as caught:
            with exclusive_profile(config, data):
                pytest.fail("must not enter")
        assert _snapshot(tmp_path) == before
    finally:
        lock.release()

    assert caught.value.state is StorageState.LOCKED


def test_exclusive_hold_refuses_a_held_init_lock_without_writing(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    lock = _lock(config / "quantide.initialize.lock")
    before = _snapshot(tmp_path)
    try:
        with pytest.raises(ProfileActivityError) as caught:
            with exclusive_profile(config, data):
                pytest.fail("must not enter")
        assert _snapshot(tmp_path) == before
    finally:
        lock.release()

    assert caught.value.state is StorageState.LOCKED


def test_exclusive_hold_refuses_an_unverifiable_lock_path(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    (config / "quantide.migrate.lock").symlink_to(config / "missing")
    before = _snapshot(tmp_path)

    with pytest.raises(ProfileActivityError) as caught:
        with exclusive_profile(config, data):
            pytest.fail("must not enter")

    assert caught.value.state is StorageState.UNKNOWN
    assert _snapshot(tmp_path) == before


def test_exclusive_hold_works_for_a_separate_data_root(tmp_path: Path) -> None:
    config, data = _roots(tmp_path)
    before = _snapshot(tmp_path)

    with exclusive_profile(config, data):
        assert (config / "quantide.initialize.lock").is_file()
        assert (data / "quantide.initialize.lock").is_file()
        assert probe_lock(data / "quantide.initialize.lock") is True

    assert _snapshot(tmp_path) == before


def test_exclusive_hold_creates_only_the_instance_scaffold_not_a_migration_lock(
    tmp_path: Path,
) -> None:
    config, data = _roots(tmp_path)
    before = _snapshot(tmp_path)

    with exclusive_profile(config, data):
        instance = config / ".quantide.pid.lock"
        assert instance.is_file()
        assert instance.stat().st_size == 0
        # The same kernel lock the running app owns is now held.
        assert probe_lock(instance) is True
        assert not (config / "quantide.migrate.lock").exists()

    assert not (config / ".quantide.pid.lock").exists()
    assert _snapshot(tmp_path) == before


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot unlink an open locked file")
def test_exclusive_hold_never_removes_a_replacement_instance_lock(
    tmp_path: Path,
) -> None:
    config, data = _roots(tmp_path)
    instance = config / ".quantide.pid.lock"
    foreign = b"foreign-owner"

    with exclusive_profile(config, data):
        # A peer replaces the path while the hold is active. The hold must not
        # delete the replacement on release.
        instance.unlink()
        instance.write_bytes(foreign)

    assert instance.read_bytes() == foreign


def test_exclusive_hold_claims_a_stale_instance_lock_without_changing_it(
    tmp_path: Path,
) -> None:
    config, data = _roots(tmp_path)
    stale = config / ".quantide.pid.lock"
    stale.write_bytes(b"")
    before = _snapshot(tmp_path)

    with exclusive_profile(config, data):
        assert probe_lock(stale) is True

    assert _snapshot(tmp_path) == before
    assert stale.read_bytes() == b""


def test_exclusive_hold_cleans_up_its_scaffold_when_the_body_raises(
    tmp_path: Path,
) -> None:
    config, data = _roots(tmp_path)
    before = _snapshot(tmp_path)

    with pytest.raises(RuntimeError):
        with exclusive_profile(config, data):
            raise RuntimeError("boom")

    assert _snapshot(tmp_path) == before


# --- Real two-process handoff coverage --------------------------------------

_STARTER = """
import sys
import time
from pathlib import Path

from quantide.core.instance_guard import acquire_instance_guard
from quantide.migrations.startup import inspect_startup_profile

config = Path(sys.argv[1])
ready, proceed, result = (Path(value) for value in sys.argv[2:5])
inspect_startup_profile(config, db_path=config / "quantide.db")
ready.write_text("ready", encoding="utf-8")
deadline = time.monotonic() + 30
while not proceed.exists():
    if time.monotonic() > deadline:
        result.write_text("TIMEOUT", encoding="utf-8")
        raise SystemExit(3)
    time.sleep(0.005)
try:
    acquire_instance_guard(config / ".quantide.pid", "CE")
except RuntimeError:
    result.write_text("REJECTED", encoding="utf-8")
else:
    result.write_text("ACQUIRED", encoding="utf-8")
"""

_GUARD_HOLDER = """
import sys
import time
from pathlib import Path

from quantide.core.instance_guard import acquire_instance_guard

config = Path(sys.argv[1])
held, release = (Path(value) for value in sys.argv[2:4])
acquire_instance_guard(config / ".quantide.pid", "CE")
held.write_text("held", encoding="utf-8")
deadline = time.monotonic() + 30
while not release.exists():
    if time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(0.005)
"""

_BACKUP_HOLDER = """
import sys
import time
from pathlib import Path

from quantide.migrations.activity import exclusive_profile

config, data, holding, release = (Path(value) for value in sys.argv[1:5])
with exclusive_profile(config, data):
    holding.write_text("holding", encoding="utf-8")
    deadline = time.monotonic() + 30
    while not release.exists():
        if time.monotonic() > deadline:
            raise SystemExit(3)
        time.sleep(0.005)
"""

_SECOND_BACKUP = """
import sys
from pathlib import Path

from quantide.migrations.activity import ProfileActivityError, exclusive_profile

config, data, result = (Path(value) for value in sys.argv[1:4])
try:
    with exclusive_profile(config, data):
        result.write_text("ENTERED", encoding="utf-8")
except ProfileActivityError:
    result.write_text("LOCKED", encoding="utf-8")
"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _profile_roots(tmp_path: Path, separate: bool) -> tuple[Path, Path]:
    from quantide.migrations.initialize import initialize_v1_profile

    config = tmp_path / "config"
    config.mkdir()
    if separate:
        data = tmp_path / "data"
        data.mkdir()
        initialize_v1_profile(config, data_home=data)
    else:
        data = config
        initialize_v1_profile(config)
    return config, data


def _child_env(config: Path, data: Path) -> dict[str, str]:
    return {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config),
        "QUANTIDE_DATA_HOME": str(data),
        "PYTHONUTF8": "1",
    }


def _spawn(script: str, *args: object, env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", script, *(str(arg) for arg in args)],
        cwd=_repo_root(),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"barrier timed out: {path.name}")
        time.sleep(0.005)


def _stop(process: subprocess.Popen[str]) -> None:
    try:
        process.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=30)


def _roots_snapshot(config: Path, data: Path):
    return _snapshot(config), None if data == config else _snapshot(data)


@pytest.mark.parametrize("separate", [False, True])
def test_backup_instance_lock_blocks_a_start_that_passed_the_guard(
    tmp_path: Path, separate: bool
) -> None:
    """The real precheck-then-guard sequence cannot overlap a backup hold.

    The starter completes ``inspect_startup_profile`` and waits at a barrier.
    The backup then enters ``exclusive_profile`` (the instance lock path did not
    exist before), the starter is released, and its real
    ``acquire_instance_guard`` must be refused for the whole backup.
    """
    config, data = _profile_roots(tmp_path, separate)
    control = tmp_path / "control"
    control.mkdir()
    ready = control / "ready"
    proceed = control / "proceed"
    result = control / "result"
    holding = control / "holding"
    release = control / "release"
    env = _child_env(config, data)
    before = _roots_snapshot(config, data)

    starter = _spawn(_STARTER, config, ready, proceed, result, env=env)
    holder = None
    try:
        _wait_for(ready)
        holder = _spawn(_BACKUP_HOLDER, config, data, holding, release, env=env)
        _wait_for(holding)
        # The backup holds the same kernel lock the app's guard uses.
        assert probe_lock(config / ".quantide.pid.lock") is True
        proceed.write_text("go", encoding="utf-8")
        assert starter.wait(timeout=30) == 0, starter.stderr.read()
        assert result.read_text(encoding="utf-8") == "REJECTED"
        assert holding.exists()
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(starter)
        if holder is not None:
            _stop(holder)

    assert _roots_snapshot(config, data) == before


@pytest.mark.parametrize("separate", [False, True])
def test_backup_refuses_while_a_real_instance_guard_is_held(tmp_path: Path, separate: bool) -> None:
    """The reverse order: a real starter owns the instance lock first."""
    config, data = _profile_roots(tmp_path, separate)
    control = tmp_path / "control"
    control.mkdir()
    held = control / "held"
    release = control / "release"
    result = control / "result"
    env = _child_env(config, data)

    starter = _spawn(_GUARD_HOLDER, config, held, release, env=env)
    try:
        _wait_for(held)
        before = _roots_snapshot(config, data)
        second = _spawn(_SECOND_BACKUP, config, data, result, env=env)
        assert second.wait(timeout=30) == 0, second.stderr.read()
        assert result.read_text(encoding="utf-8") == "LOCKED"
        assert _roots_snapshot(config, data) == before
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(starter)


@pytest.mark.parametrize("separate", [False, True])
def test_second_backup_is_refused_during_the_hold_and_succeeds_after(
    tmp_path: Path, separate: bool
) -> None:
    """A real second CLI backup is LOCKED during the hold and succeeds after."""
    config, data = _profile_roots(tmp_path, separate=separate)
    control = tmp_path / "control"
    control.mkdir()
    holding = control / "holding"
    release = control / "release"
    out = tmp_path / "out"
    out.mkdir()
    target = out / "bundle"
    env = _child_env(config, data)
    holder = _spawn(_BACKUP_HOLDER, config, data, holding, release, env=env)
    try:
        _wait_for(holding)
        first = subprocess.run(
            [
                sys.executable,
                "-m",
                "quantide.cli",
                "backup",
                "--output",
                str(target),
                "--json",
            ],
            cwd=_repo_root(),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        assert first.returncode == 5, first.stdout + first.stderr
        assert not target.exists()
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(holder)

    second = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.cli",
            "backup",
            "--output",
            str(target),
            "--json",
        ],
        cwd=_repo_root(),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert target.exists()

    verified = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.cli",
            "backup",
            "verify",
            "--bundle",
            str(target),
            "--json",
        ],
        cwd=_repo_root(),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr
