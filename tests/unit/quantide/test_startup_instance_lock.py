"""Real product startup acquires the instance lock before its first write.

The service entry point is ``quantide.app.init`` / ``create_app`` in an isolated
subprocess. A deterministic file barrier proves that when a backup already holds
the instance lock, the real startup path cannot open a writable SQLite
connection, create a session key, recover tasks or initialize extensions before
being refused. The reverse order, a failed startup that releases its lock, and
a normal fresh/existing boot are covered too.

No network listener is started and no real installed service is touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.migrations.initialize import INSTANCE_LOCK_NAME, PROFILE_LOCK_NAME

_REPO = Path(__file__).resolve().parents[4]


def _profile(tmp_path: Path, *, separate: bool = False) -> tuple[Path, Path]:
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


def _env(config: Path, data: Path) -> dict[str, str]:
    return {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config),
        "QUANTIDE_DATA_HOME": str(data),
        "PYTHONUTF8": "1",
    }


def _spawn(script: str, *args: object, env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", script, *(str(a) for a in args)],
        cwd=str(_REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _wait(path: Path, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"barrier timeout: {path.name}")
        time.sleep(0.005)


def _stop(process: subprocess.Popen[str]) -> None:
    try:
        process.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=90)


def _tree(root: Path) -> dict[str, tuple[str, str]]:
    import hashlib

    snapshot: dict[str, tuple[str, str]] = {}
    for item in sorted(root.rglob("*")):
        key = str(item.relative_to(root))
        if item.is_symlink():
            snapshot[key] = ("link", str(item.readlink()))
        elif item.is_file():
            # Windows byte-range locks block read_bytes even on an empty file.
            # Compare empty lock identity and mtime before and during ownership.
            if key in {INSTANCE_LOCK_NAME, PROFILE_LOCK_NAME}:
                info = item.stat()
                if info.st_size == 0:
                    snapshot[key] = ("empty-lock", f"{info.st_ino}:{info.st_mtime_ns}")
                    continue
            snapshot[key] = ("file", hashlib.sha256(item.read_bytes()).hexdigest())
        else:
            snapshot[key] = ("dir", "")
    return snapshot


_BACKUP_HOLDER = """
import sys, time
from pathlib import Path
from quantide.migrations.activity import exclusive_profile
config, data, holding, release = (Path(v) for v in sys.argv[1:5])
with exclusive_profile(config, data):
    holding.write_text("holding")
    deadline = time.monotonic() + 60
    while not release.exists():
        if time.monotonic() > deadline:
            raise SystemExit(3)
        time.sleep(0.005)
"""

# Real product startup whose first read-only storage decision is gated, then
# released after a backup has taken the instance lock. It must fail before
# importing page modules (which create the session key) or opening SQLite.
_START_AFTER_GATED_PRECHECK = """
import sys, time
from pathlib import Path
import quantide.migrations.startup as startup_module

real = startup_module.inspect_startup_profile
config, data, ready, proceed, result = (Path(v) for v in sys.argv[1:6])
state = {"first": True}

def gated(*args, **kwargs):
    decision = real(*args, **kwargs)
    if state["first"]:
        state["first"] = False
        ready.write_text("ready")
        deadline = time.monotonic() + 60
        while not proceed.exists():
            if time.monotonic() > deadline:
                raise SystemExit(3)
            time.sleep(0.005)
    return decision

startup_module.inspect_startup_profile = gated

# Importing the real product entry runs its module-level ``app = init()``. The
# gated read-only precheck above is therefore the first thing it does.
try:
    import quantide.app  # noqa: F401
except BaseException as error:
    result.write_text(type(error).__name__ + ":" + str(error))
else:
    result.write_text("STARTED")
"""

# A real running service would have completed init and still hold the instance
# lock. This holder does exactly that without starting a listener.
_STARTED_HOLDER = """
import sys, time
from pathlib import Path
import quantide.app  # module-level ``app = init()`` is the real startup
ready, release = (Path(v) for v in sys.argv[1:3])
ready.write_text("ready")
deadline = time.monotonic() + 60
while not release.exists():
    if time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(0.005)
"""

_FAIL_AFTER_LOCK = """
import sys
from pathlib import Path
from quantide import app_factory

config = Path(sys.argv[1])

def fail(*args, **kwargs):
    raise RuntimeError("forced-after-lock-failure")

app_factory._startup_storage = fail
try:
    app_factory.create_app(app_config_dir=config, enforce_single_instance=True)
except BaseException as error:
    Path(sys.argv[2]).write_text(type(error).__name__)
"""

# The real product entry, failing after the lock and after page imports created
# their app-owned session key. A directory this call created must be removed.
_PRODUCT_FAIL_CREATED = """
import sys
from pathlib import Path
import quantide.migrations.initialize as initialize_module

def fail(*args, **kwargs):
    raise RuntimeError("forced-after-lock-failure")

initialize_module.initialize_v1_profile = fail
try:
    import quantide.app  # noqa: F401
except BaseException as error:
    Path(sys.argv[1]).write_text(type(error).__name__)
else:
    Path(sys.argv[1]).write_text("STARTED")
"""


_CREATE_AFTER_GATED_PRECHECK = """
import sys, time
from pathlib import Path
from quantide import app_factory

real = app_factory._initialization_profile
ready, proceed, result = (Path(v) for v in sys.argv[1:4])
state = {"first": True}

def gated():
    decision = real()
    if state["first"]:
        state["first"] = False
        ready.write_text("ready")
        deadline = time.monotonic() + 90
        while not proceed.exists():
            if time.monotonic() > deadline:
                raise SystemExit(3)
            time.sleep(0.005)
    return decision

app_factory._initialization_profile = gated
try:
    app_factory.create_app(
        app_config_dir=Path(sys.argv[4]), enforce_single_instance=True
    )
except BaseException as error:
    result.write_text(type(error).__name__ + ":" + str(error))
else:
    result.write_text("STARTED")
"""


def _assert_no_business_write(config: Path, data: Path, before: dict) -> None:
    """Assert a refused startup adds no session key, WAL or business rows."""
    assert not (config / ".session-key").exists()
    for root in {config, data}:
        assert not (root / "quantide.db-wal").exists()
        assert not (root / "quantide.db-shm").exists()
    after = _tree(config)
    for key, value in before.items():
        assert after.get(key) == value, key
    # Only the backup's own lock scaffolding may be new.
    assert set(after) - set(before) <= {".quantide.pid.lock", "quantide.initialize.lock"}


@pytest.mark.parametrize("separate", [False, True])
def test_real_startup_passed_precheck_cannot_write_when_backup_holds_lock(
    tmp_path: Path, separate: bool
) -> None:
    """The precise prior race: read-only precheck passes, backup then holds."""
    config, data = _profile(tmp_path, separate=separate)
    control = tmp_path / "control"
    control.mkdir()
    ready, proceed, result = control / "ready", control / "proceed", control / "result"
    holding, release = control / "holding", control / "release"
    env = _env(config, data)
    before = _tree(config)

    starter = _spawn(
        _START_AFTER_GATED_PRECHECK, config, data, ready, proceed, result, env=env
    )
    holder = None
    try:
        _wait(ready)
        holder = _spawn(_BACKUP_HOLDER, config, data, holding, release, env=env)
        _wait(holding)
        proceed.write_text("go", encoding="utf-8")
        assert starter.wait(timeout=180) == 0, starter.stderr.read()
        outcome = result.read_text(encoding="utf-8")
        assert outcome.startswith("RuntimeError:")
        assert "已经在运行" in outcome
        _assert_no_business_write(config, data, before)
        assert holding.exists()
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(starter)
        if holder is not None:
            _stop(holder)


def test_direct_create_app_takes_the_lock_before_writable_storage(
    tmp_path: Path,
) -> None:
    """create_app's own precheck race must not reach the writable SQLite open."""
    config, data = _profile(tmp_path)
    control = tmp_path / "control"
    control.mkdir()
    ready, proceed, result = control / "ready", control / "proceed", control / "result"
    holding, release = control / "holding", control / "release"
    env = _env(config, data)
    before = _tree(config)

    starter = _spawn(
        _CREATE_AFTER_GATED_PRECHECK, ready, proceed, result, config, env=env
    )
    holder = None
    try:
        _wait(ready)
        holder = _spawn(_BACKUP_HOLDER, config, data, holding, release, env=env)
        _wait(holding)
        proceed.write_text("go", encoding="utf-8")
        assert starter.wait(timeout=180) == 0, starter.stderr.read()
        outcome = result.read_text(encoding="utf-8")
        assert outcome.startswith("RuntimeError:")
        assert "已经在运行" in outcome
        assert not (config / "quantide.db-wal").exists()
        after = _tree(config)
        for key, value in before.items():
            assert after.get(key) == value, key
        # Importing the factory writes nothing, and the lock refusal happens
        # before page/session initialization, so only the backup scaffold is new.
        assert not (config / ".session-key").exists()
        assert set(after) - set(before) <= {".quantide.pid.lock", "quantide.initialize.lock"}
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(starter)
        if holder is not None:
            _stop(holder)


@pytest.mark.parametrize("separate", [False, True])
def test_real_startup_refuses_read_only_when_backup_already_holds_lock(
    tmp_path: Path, separate: bool
) -> None:
    config, data = _profile(tmp_path, separate=separate)
    control = tmp_path / "control"
    control.mkdir()
    holding, release = control / "holding", control / "release"
    result = control / "result"
    env = _env(config, data)
    before = _tree(config)

    holder = _spawn(_BACKUP_HOLDER, config, data, holding, release, env=env)
    try:
        _wait(holding)
        starter = _spawn(
            """
import sys
from pathlib import Path
result = Path(sys.argv[1])
try:
    import quantide.app  # noqa: F401
except BaseException as error:
    result.write_text(type(error).__name__ + ":" + str(error))
else:
    result.write_text("STARTED")
""",
            result,
            env=env,
        )
        assert starter.wait(timeout=180) == 0, starter.stderr.read()
        outcome = result.read_text(encoding="utf-8")
        assert outcome.startswith("StartupStorageError:")
        assert "LOCKED" in outcome or "初始化" in outcome or "锁" in outcome
        _assert_no_business_write(config, data, before)
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(holder)


@pytest.mark.parametrize("separate", [False, True])
def test_backup_refused_when_real_startup_already_holds_lock(
    tmp_path: Path, separate: bool
) -> None:
    config, data = _profile(tmp_path, separate=separate)
    control = tmp_path / "control"
    control.mkdir()
    ready, release = control / "ready", control / "release"
    env = _env(config, data)

    holder = _spawn(_STARTED_HOLDER, ready, release, env=env)
    try:
        _wait(ready, timeout=180)
        # The backup precondition sees the running product's instance lock.
        activity = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; from pathlib import Path; "
                "from quantide.migrations.activity import inspect_profile_activity; "
                "a = inspect_profile_activity(Path(sys.argv[1]), Path(sys.argv[2])); "
                "print(json.dumps({'state': a.state.value, 'held': list(a.held)}))",
                str(config),
                str(data),
            ],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        assert activity.returncode == 0, activity.stderr
        payload = json.loads(activity.stdout)
        assert payload["state"] == "RUNNING"
        assert "service" in payload["held"]

        out = tmp_path / "out"
        out.mkdir()
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "quantide.cli",
                "backup",
                "--output",
                str(out / "bundle"),
                "--json",
            ],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        # A running service whose open database left a WAL is refused before a
        # snapshot is read; either way no bundle is published.
        assert process.returncode != 0, process.stdout + process.stderr
        assert not (out / "bundle").exists()
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(holder)


def test_failed_startup_after_lock_releases_only_its_scaffolding(
    tmp_path: Path,
) -> None:
    config, data = _profile(tmp_path)
    result = tmp_path / "result"
    env = _env(config, data)
    import_lock = config / ".quantide.pid.lock"
    import_lock.write_bytes(b"")  # pre-existing app-owned lock file
    before = import_lock.read_bytes()

    process = subprocess.run(
        [sys.executable, "-c", _FAIL_AFTER_LOCK, str(config), str(result)],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert result.read_text(encoding="utf-8") == "RuntimeError"
    # A pre-existing lock file is not this call's creation; keep it byte-exact.
    assert import_lock.read_bytes() == before
    assert not (config / ".quantide.pid").exists()

    # The failed call released the kernel lock: a fresh guard can take it.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from quantide.core.instance_guard import acquire_instance_guard, release_instance_guard; "
            "p=Path(" + repr(str(config)) + ")/'.quantide.pid'; acquire_instance_guard(p, 'CE'); release_instance_guard(p); print('FREE')",
        ],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr
    assert "FREE" in probe.stdout


def test_product_startup_failure_removes_only_the_directory_it_created(
    tmp_path: Path,
) -> None:
    """The real entry cleans a created config dir, including its session key."""
    config = tmp_path / "config"
    result = tmp_path / "result"
    env = _env(config, config)

    process = subprocess.run(
        [sys.executable, "-c", _PRODUCT_FAIL_CREATED, str(result)],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert result.read_text(encoding="utf-8") == "RuntimeError"
    assert not config.exists()


def test_fresh_startup_succeeds_holds_lock_and_blocks_a_second_start(
    tmp_path: Path,
) -> None:
    """A genuine fresh install still boots and keeps the lock while running."""
    config = tmp_path / "config"
    control = tmp_path / "control"
    control.mkdir()
    ready, release, result = control / "ready", control / "release", control / "result"
    env = _env(config, config)

    starter = _spawn(
        """
import sys, time
from pathlib import Path
import quantide.app  # module-level ``app = init()`` is the real startup
ready, release, result = (Path(v) for v in sys.argv[1:4])
ready.write_text("ready")
deadline = time.monotonic() + 60
while not release.exists():
    if time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(0.005)
result.write_text("OK")
""",
        ready,
        release,
        result,
        env=env,
    )
    try:
        _wait(ready, timeout=180)
        assert (config / ".quantide.pid.lock").is_file()
        assert (config / ".quantide.pid").is_file()

        second = subprocess.run(
            [sys.executable, "-c", "import quantide.app"],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        # A live service refuses a second boot before it can write, whether the
        # read-only gate sees its open WAL or the instance lock itself.
        assert second.returncode != 0
        assert starter.poll() is None
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(starter)

    assert result.read_text(encoding="utf-8") == "OK"
    assert not (config / ".quantide.pid").exists()
    # After the service stops, the fresh install is a complete CURRENT profile.
    from quantide.migrations import inspect_production_profile

    inspection = inspect_production_profile(
        config / "quantide.db",
        config_manifest_path=config / "config_manifest.json",
        data_manifest_path=config / "data_manifest.json",
        config_dir=config,
        data_home=config,
    )
    assert inspection.state.value == "CURRENT"


@pytest.mark.parametrize("separate", [False, True])
def test_factory_import_alone_writes_nothing_while_backup_holds_lock(
    tmp_path: Path, separate: bool
) -> None:
    """A bare ``import quantide.app_factory`` must not create a session key."""
    config, data = _profile(tmp_path, separate=separate)
    control = tmp_path / "control"
    control.mkdir()
    holding, release = control / "holding", control / "release"
    result = control / "result"
    env = _env(config, data)
    before, before_data = _tree(config), _tree(data)

    holder = _spawn(_BACKUP_HOLDER, config, data, holding, release, env=env)
    try:
        _wait(holding)
        process = subprocess.run(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import quantide.app_factory; "
                "Path(__import__('sys').argv[1]).write_text('IMPORTED')",
                str(result),
            ],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        assert process.returncode == 0, process.stdout + process.stderr
        assert result.read_text(encoding="utf-8") == "IMPORTED"
        assert not (config / ".session-key").exists()
        assert not (config / ".session-key.lock").exists()
        for root in {config, data}:
            assert not (root / "quantide.db-wal").exists()
            assert not (root / "quantide.db-shm").exists()
        after, after_data = _tree(config), _tree(data)
        for key, value in before.items():
            assert after.get(key) == value, key
        assert set(after) - set(before) <= {".quantide.pid.lock", "quantide.initialize.lock"}
        if data != config:
            for key, value in before_data.items():
                assert after_data.get(key) == value, key
            assert set(after_data) - set(before_data) <= {"quantide.initialize.lock"}
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(holder)


def test_factory_import_does_not_create_a_missing_config_directory(
    tmp_path: Path,
) -> None:
    """Importing the factory alone must not create even the config home."""
    config = tmp_path / "missing-config"
    env = _env(config, config)

    process = subprocess.run(
        [sys.executable, "-c", "import quantide.app_factory"],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert not config.exists()


def test_fresh_startup_accepts_only_app_owned_bootstrap_scaffolding(
    tmp_path: Path,
) -> None:
    """Early lock/PID/session scaffolding does not make a fresh dir refuse itself."""
    config = tmp_path / "config"
    config.mkdir()
    session = config / ".session-key"
    session.write_text("x" * 64, encoding="utf-8")
    (config / ".session-key.lock").write_bytes(b"")
    (config / ".quantide.pid").write_text("9999999", encoding="utf-8")
    (config / ".quantide.pid.lock").write_bytes(b"")
    (config / "quantide.initialize.lock").write_bytes(b"")
    env = _env(config, config)

    process = subprocess.run(
        [sys.executable, "-c", "import quantide.app"],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert (config / "quantide.db").is_file()
    assert (config / "config_manifest.json").is_file()
    assert session.read_text(encoding="utf-8") == "x" * 64
    # The stale PID file pre-existed this run, so the guard must not delete it
    # without a creation credential; it is only overwritten while running.
    assert (config / ".quantide.pid").is_file()
    assert (config / ".quantide.pid").read_text(encoding="utf-8").strip().isdigit()


def test_legacy_profile_is_refused_without_creating_a_lock(tmp_path: Path) -> None:
    import sqlite3

    config = tmp_path / "config"
    config.mkdir()
    connection = sqlite3.connect(config / "quantide.db")
    try:
        connection.execute("CREATE TABLE legacy_fact (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    before = _tree(config)
    env = _env(config, config)

    process = subprocess.run(
        [sys.executable, "-c", "import quantide.app"],
        cwd=str(_REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert process.returncode != 0
    assert "不支持从 v0.5 或更早版本升级" in (process.stderr + process.stdout)
    assert _tree(config) == before
    assert not (config / ".quantide.pid.lock").exists()
    assert not (config / ".quantide.pid").exists()
    assert not (config / ".session-key").exists()

def test_normal_single_instance_refusal_names_the_running_service(
    tmp_path: Path,
) -> None:
    """A held instance lock alone still produces the familiar refusal."""
    config, data = _profile(tmp_path)
    control = tmp_path / "control"
    control.mkdir()
    ready, release = control / "ready", control / "release"
    env = _env(config, data)

    holder = _spawn(
        """
import sys, time
from pathlib import Path
from quantide.core.instance_guard import acquire_instance_guard
config = Path(sys.argv[1]); ready, release = (Path(v) for v in sys.argv[2:4])
acquire_instance_guard(config / ".quantide.pid", "Millionaire")
ready.write_text("ready")
deadline = time.monotonic() + 60
while not release.exists():
    if time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(0.005)
""",
        config,
        ready,
        release,
        env=env,
    )
    try:
        _wait(ready)
        second = subprocess.run(
            [sys.executable, "-c", "import quantide.app"],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        assert second.returncode != 0
        assert "已经在运行" in (second.stderr + second.stdout)
        assert not (config / ".session-key").exists()

        activity = subprocess.run(
            [sys.executable, "-m", "quantide.cli", "backup", "activity", "--json"],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        assert activity.returncode == 5, activity.stdout + activity.stderr
        payload = json.loads(activity.stdout)
        assert payload["status"] == "RUNNING"
        assert "service" in payload["data"]["held"]
    finally:
        release.write_text("release", encoding="utf-8")
        _stop(holder)
