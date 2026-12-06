"""The read-only ``doctor`` / ``migrate check`` CLI wiring (real entry point).

These cases drive the *actual* ``python -m quantide.cli`` argument parser and
dispatch (not the payload functions directly), so the parser registration, the
``_run_upgrade`` branch and the JSON emission are all exercised as a user runs
them. Each case runs in a fresh subprocess with an isolated config/data home;
nothing is installed, no service manager is touched and no network is used.

Covered:
* ``doctor --json`` and ``migrate check --json`` are registered and dispatch;
* empty config home -> ``MISSING``, exit 2, no files created;
* initialized v1 profile -> ``CURRENT``, exit 0, profile bytes unchanged;
* crossed config/data pairing -> refused (exit 4), profile bytes unchanged.

The CLI must never open a writable connection to the source profile: every case
asserts the profile file set/hashes are unchanged after the command.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]


def _run_cli(args: list[str], config_home: Path, data_home: Path) -> tuple[int, dict, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUANTIDE_")}
    env["QUANTIDE_CONFIG_HOME"] = str(config_home)
    env["QUANTIDE_DATA_HOME"] = str(data_home)
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "quantide.cli", *args],
        capture_output=True,
        cwd=str(REPO),
        env=env,
        timeout=120,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    payload = json.loads(result.stdout) if result.stdout.strip() else {}
    return result.returncode, payload, result.stderr


def _snapshot(directory: Path) -> dict[str, str]:
    if not directory.exists():
        return {}
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def test_doctor_and_migrate_check_are_registered() -> None:
    """Both read-only commands appear in the parser help."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUANTIDE_")}
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "quantide.cli", "--help"],
        capture_output=True,
        cwd=str(REPO),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0
    assert "doctor" in result.stdout
    assert "migrate" in result.stdout


def test_empty_config_home_is_missing_and_writes_nothing(tmp_path: Path) -> None:
    """An empty config home reports MISSING (exit 2) and creates no files."""
    config = tmp_path / "config"
    config.mkdir()
    data = tmp_path / "data"

    for command in (["doctor", "--json"], ["migrate", "check", "--json"]):
        code, payload, _ = _run_cli(command, config, data)
        assert code == 2, (command, code)
        assert payload["status"] == "MISSING"
        assert payload["exit_code"] == 2
        assert list(config.iterdir()) == []


def test_initialized_profile_is_current_without_rewriting(tmp_path: Path) -> None:
    """A CURRENT v1 profile reports CURRENT (exit 0) and is byte-unchanged."""
    config = tmp_path / "config"
    config.mkdir()
    data = tmp_path / "data"
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUANTIDE_")}
    env["PYTHONPATH"] = str(REPO)
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path;"
                "from quantide.migrations import initialize_v1_profile;"
                f"initialize_v1_profile(Path({str(config)!r}))"
            ),
        ],
        check=True,
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    before = _snapshot(config)

    for command in (["doctor", "--json"], ["migrate", "check", "--json"]):
        code, payload, _ = _run_cli(command, config, data)
        assert code == 0, (command, code)
        assert payload["status"] == "CURRENT"
        assert payload["data"]["db_schema"] == 1
        assert _snapshot(config) == before


def test_cross_paired_profile_is_refused_without_writing(tmp_path: Path) -> None:
    """A crossed data manifest is refused (exit 4) and the profile is unchanged."""
    config_a = tmp_path / "config-a"
    config_b = tmp_path / "config-b"
    config_a.mkdir()
    config_b.mkdir()
    data = tmp_path / "data"
    env = {k: v for k, v in os.environ.items() if not k.startswith("QUANTIDE_")}
    env["PYTHONPATH"] = str(REPO)
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path;"
                "from quantide.migrations import initialize_v1_profile;"
                f"a=Path({str(config_a)!r});b=Path({str(config_b)!r});"
                "initialize_v1_profile(a);initialize_v1_profile(b);"
                "(a/'data_manifest.json').write_bytes((b/'data_manifest.json').read_bytes())"
            ),
        ],
        check=True,
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    before = _snapshot(config_a)

    for command in (["doctor", "--json"], ["migrate", "check", "--json"]):
        code, payload, _ = _run_cli(command, config_a, data)
        assert code == 4, (command, code)
        assert payload["status"] == "VERSION_TABLE_INCONSISTENT"
        assert _snapshot(config_a) == before
