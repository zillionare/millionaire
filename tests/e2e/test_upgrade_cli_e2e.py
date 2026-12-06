"""Fresh-process regression for the read-only ``doctor`` / ``migrate check`` CLI.

Each case runs the real CLI in a separate interpreter with an audit hook that
blocks sockets, then compares byte-level snapshots of both profile roots before
and after the run. Storage decisions are never mocked; profiles are built with
the production initializer and damaged on purpose.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from filelock import FileLock

from quantide.migrations import initialize_v1_profile
from tests.e2e.support import upgrade_cli_worker

WORKER = Path(upgrade_cli_worker.__file__).resolve()
DATABASE_FILE_NAME = "quantide.db"
PROFILE_LOCK_NAME = "quantide.initialize.lock"


def _snapshot(*roots: Path) -> dict[str, bytes]:
    state: dict[str, bytes] = {}
    for root in roots:
        if not root.exists():
            continue
        for item in sorted(root.rglob("*")):
            key = f"{root.name}/{item.relative_to(root)}"
            state[key] = item.read_bytes() if item.is_file() else b"<dir>"
    return state


def _profile(root: Path) -> tuple[Path, Path]:
    config_home = root / "config-home"
    data_home = root / "data-home"
    config_home.mkdir(parents=True)
    data_home.mkdir()
    initialize_v1_profile(config_home, data_home=data_home)
    return config_home, data_home


def _run(
    tmp_path: Path,
    config_home: Path,
    data_home: Path | None,
    *command: str,
) -> tuple[int, dict[str, object], str, str]:
    result_path = tmp_path / "worker-result.json"
    argv = [
        sys.executable,
        str(WORKER),
        str(config_home),
        str(data_home) if data_home is not None else "-",
        str(result_path),
        *command,
    ]
    home = tmp_path / "isolated-home"
    home.mkdir(exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("QUANTIDE_")
    }
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    completed = subprocess.run(
        argv,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    result = json.loads(result_path.read_text(encoding="utf-8"))
    return completed.returncode, result, completed.stdout, completed.stderr


def _json(stdout: str) -> dict[str, object]:
    return json.loads(stdout)


def test_current_profile_is_read_only_and_can_move(tmp_path):
    config_home, data_home = _profile(tmp_path)
    moved_config = tmp_path / "moved-config"
    moved_data = tmp_path / "moved-data"
    config_home.rename(moved_config)
    data_home.rename(moved_data)
    before = _snapshot(moved_config, moved_data)

    code, result, stdout, _stderr = _run(
        tmp_path, moved_config, moved_data, "doctor", "--json"
    )

    assert code == 0
    payload = _json(stdout)
    assert payload["status"] == "CURRENT"
    assert payload["data"]["pending"] == []
    assert result["web_imported"] is False
    assert result["research_imported"] is False
    assert result["sqlite_initialized"] is False
    assert _snapshot(moved_config, moved_data) == before


def test_empty_root_is_not_created(tmp_path):
    config_home = tmp_path / "empty-config"
    config_home.mkdir()

    code, _result, stdout, _stderr = _run(
        tmp_path, config_home, None, "migrate", "check", "--json"
    )

    assert code == 2
    payload = _json(stdout)
    assert payload["status"] == "MISSING"
    assert payload["data"]["pending"] == []
    assert list(config_home.iterdir()) == []


def test_legacy_database_is_refused_without_writing(tmp_path):
    config_home = tmp_path / "legacy-config"
    config_home.mkdir()
    import sqlite3

    with sqlite3.connect(config_home / DATABASE_FILE_NAME) as connection:
        connection.execute("CREATE TABLE old_orders (id INTEGER PRIMARY KEY)")
    before = _snapshot(config_home)

    code, _result, stdout, _stderr = _run(
        tmp_path, config_home, None, "doctor", "--json"
    )

    payload = _json(stdout)
    assert code == 4
    assert payload["status"] == "UNVERSIONED_LEGACY"
    assert "不支持" in payload["diagnostics"][0]["message"]
    assert _snapshot(config_home) == before


def test_newer_database_is_refused_without_writing(tmp_path):
    config_home, data_home = _profile(tmp_path)
    import sqlite3

    with sqlite3.connect(config_home / DATABASE_FILE_NAME) as connection:
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (2, 'future_only_migration', ?, '2026-01-01T00:00:00Z', '0.7.0')",
            ("sha256:" + "1" * 64,),
        )
        connection.execute("PRAGMA user_version = 2")
    before = _snapshot(config_home, data_home)

    code, _result, stdout, _stderr = _run(
        tmp_path, config_home, data_home, "doctor", "--json"
    )

    payload = _json(stdout)
    assert code == 4
    assert payload["status"] == "DATABASE_NEWER"
    assert _snapshot(config_home, data_home) == before


def test_checksum_mismatch_is_refused_without_writing(tmp_path):
    config_home, data_home = _profile(tmp_path)
    import sqlite3

    with sqlite3.connect(config_home / DATABASE_FILE_NAME) as connection:
        connection.execute(
            "UPDATE schema_migrations SET checksum = ?", ("sha256:" + "0" * 64,)
        )
    before = _snapshot(config_home, data_home)

    code, _result, stdout, _stderr = _run(
        tmp_path, config_home, data_home, "migrate", "check", "--json"
    )

    payload = _json(stdout)
    assert code == 4
    assert payload["status"] == "CHECKSUM_MISMATCH"
    assert _snapshot(config_home, data_home) == before


def test_cross_paired_roots_are_refused_without_writing(tmp_path):
    config_a, _data_a = _profile(tmp_path / "a")
    _config_b, data_b = _profile(tmp_path / "b")
    before = _snapshot(config_a, data_b)

    code, _result, stdout, _stderr = _run(
        tmp_path, config_a, data_b, "doctor", "--json"
    )

    payload = _json(stdout)
    assert code == 4
    assert payload["status"] == "VERSION_TABLE_INCONSISTENT"
    assert _snapshot(config_a, data_b) == before


def test_held_profile_lock_is_reported_without_creating_a_lock(tmp_path):
    config_home, data_home = _profile(tmp_path)
    lock_path = config_home / PROFILE_LOCK_NAME
    lock_path.touch()
    before = _snapshot(config_home, data_home)

    with FileLock(str(lock_path), timeout=0):
        code, _result, stdout, _stderr = _run(
            tmp_path, config_home, data_home, "doctor", "--json"
        )

    payload = _json(stdout)
    assert code == 5
    assert payload["status"] == "LOCKED"
    assert _snapshot(config_home, data_home) == before


def test_json_diagnostics_never_leak_profile_paths(tmp_path):
    config_home = tmp_path / "sensitive-config-name"
    config_home.mkdir()

    code, _result, stdout, _stderr = _run(
        tmp_path, config_home, None, "doctor", "--json"
    )

    payload = _json(stdout)
    assert code == 2
    assert str(config_home) not in stdout
    assert str(tmp_path) not in stdout
    assert "sensitive-config-name" not in json.dumps(payload)


@pytest.mark.parametrize("command", [("doctor",), ("migrate", "check")])
def test_text_output_is_actionable(tmp_path, command):
    config_home, data_home = _profile(tmp_path)

    code, _result, stdout, _stderr = _run(
        tmp_path, config_home, data_home, *command
    )

    assert code == 0
    assert "状态: CURRENT" in stdout
    assert "待执行迁移: 无" in stdout
    assert str(config_home) not in stdout
