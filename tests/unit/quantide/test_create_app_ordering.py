"""Real-process ordering of the create_app first-install path (batch 5).

These cases run each step in a *fresh* interpreter process (``subprocess``), so
module import side effects and process-global singletons cannot leak between the
"import" and "create" phases. The config home is set in the environment before
import, and the instance gate is left at its default (enabled). The only
stand-ins are external boundaries: no uvicorn listener is started and no real
service is touched.

The ordering contract pinned here:

    read-only check -> instance ownership -> read-only recheck under the lock
    -> (only if allowed) create/open the database and run business init

Failure cases:
* a crossed profile placed before import is refused, and importing the factory
  writes no ``.session-key``/lock/database;
* when the instance lock is already held, ``create_app`` refuses without
  creating a database, manifest or session key.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _run(script: str, env_extra: dict[str, str], timeout: float = 120) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUANTIDE_")}
    env.update(env_extra)
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        cwd=str(REPO),
        env=env,
        timeout=timeout,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise AssertionError(
            f"child failed ({result.returncode})\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_import_has_no_side_effects_and_crossed_profile_is_refused(
    tmp_path: Path,
) -> None:
    """A crossed profile set up before import: import writes nothing, then refuse."""
    config_a = tmp_path / "config-a"
    config_b = tmp_path / "config-b"
    config_a.mkdir()
    config_b.mkdir()
    script = f"""
import hashlib, json
from pathlib import Path
from quantide.migrations import initialize_v1_profile
a = Path({str(config_a)!r}); b = Path({str(config_b)!r})
initialize_v1_profile(a); initialize_v1_profile(b)
(a / "data_manifest.json").write_bytes((b / "data_manifest.json").read_bytes())
before = hashlib.sha256((a / "data_manifest.json").read_bytes()).hexdigest()
# Import the factory AFTER the crossed profile exists. It must not write.
import quantide.app_factory
imported_key = (a / ".session-key").exists()
from quantide.app_factory import create_app
from quantide.migrations.startup import StartupStorageError
refused = None
try:
    create_app(app_config_dir=a, enforce_single_instance=True)
except StartupStorageError as error:
    refused = str(error.state)
after = hashlib.sha256((a / "data_manifest.json").read_bytes()).hexdigest()
print(json.dumps({{
    "imported_key": imported_key,
    "refused": refused,
    "manifest_unchanged": before == after,
    "session_key": (a / ".session-key").exists(),
}}))
"""
    out = _run(
        script,
        {"QUANTIDE_CONFIG_HOME": str(config_a), "QUANTIDE_DATA_HOME": str(tmp_path / "data")},
    )
    assert out["imported_key"] is False, "importing app_factory wrote a session key"
    assert out["refused"] is not None, "crossed profile was not refused"
    assert out["manifest_unchanged"] is True
    assert out["session_key"] is False


def test_held_instance_lock_refuses_without_creating_files(tmp_path: Path) -> None:
    """A held instance lock refuses before creating db/manifest/session key."""
    config = tmp_path / "config"
    config.mkdir()
    script = f"""
import json
from pathlib import Path
from filelock import FileLock
cfg = Path({str(config)!r})
lock = FileLock(str(cfg / ".quantide.pid") + ".lock")
lock.acquire()
try:
    from quantide.app_factory import create_app
    refused = None
    try:
        create_app(app_config_dir=cfg, enforce_single_instance=True)
    except RuntimeError as error:
        refused = str(error)
    print(json.dumps({{
        "refused": refused is not None,
        "db": (cfg / "quantide.db").exists(),
        "config_manifest": (cfg / "config_manifest.json").exists(),
        "session_key": (cfg / ".session-key").exists(),
    }}))
finally:
    lock.release()
"""
    out = _run(
        script, {"QUANTIDE_CONFIG_HOME": str(config), "QUANTIDE_DATA_HOME": str(tmp_path / "data")}
    )
    assert out["refused"] is True
    assert out["db"] is False
    assert out["config_manifest"] is False
    assert out["session_key"] is False


def test_first_install_then_restart_in_separate_processes(tmp_path: Path) -> None:
    """A fresh process installs a v1 profile; a second process does not rebuild."""
    config = tmp_path / "config"
    env = {"QUANTIDE_CONFIG_HOME": str(config), "QUANTIDE_DATA_HOME": str(tmp_path / "data")}
    first = _run(
        f"""
import hashlib, json
from pathlib import Path
from quantide.app_factory import create_app
from quantide.data.sqlite import db
from quantide.web.auth.manager import AuthManager
cfg = Path({str(config)!r})
app = create_app(app_config_dir=cfg, enforce_single_instance=True)
auth = AuthManager.get_instance()
if auth is not None:
    auth.close()
db.close()
files = {{n: hashlib.sha256((cfg / n).read_bytes()).hexdigest()
          for n in ("quantide.db", "config_manifest.json", "data_manifest.json")}}
print(json.dumps({{"ok": app is not None, "files": files}}))
""",
        env,
    )
    assert first["ok"] is True
    second = _run(
        f"""
import hashlib, json
from pathlib import Path
from quantide.app_factory import create_app
from quantide.data.sqlite import db
from quantide.web.auth.manager import AuthManager
cfg = Path({str(config)!r})
app = create_app(app_config_dir=cfg, enforce_single_instance=True)
auth = AuthManager.get_instance()
if auth is not None:
    auth.close()
db.close()
files = {{n: hashlib.sha256((cfg / n).read_bytes()).hexdigest()
          for n in ("quantide.db", "config_manifest.json", "data_manifest.json")}}
print(json.dumps({{"ok": app is not None, "files": files}}))
""",
        env,
    )
    assert second["ok"] is True
    assert second["files"] == first["files"], "restart rebuilt the profile"
