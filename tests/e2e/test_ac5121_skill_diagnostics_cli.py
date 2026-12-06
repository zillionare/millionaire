"""AC-5121 real CLI warning/repair behavior for registered Agent copies."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.storage_versions import PLUGIN_API_VERSION, get_version_info

ROOT = Path(__file__).resolve().parents[2]
SKILL_ID = "millionaire-factor-mining"
SKILL_PATH = Path(SKILL_ID) / "SKILL.md"
APP_VERSION = get_version_info().app_version


def _old_copy(skill_version: str, plugin_api_version: int) -> bytes:
    return (
        f"---\nname: {SKILL_ID}\n"
        f"skill_version: {skill_version}\n"
        f"plugin_api_version: {plugin_api_version}\n---\n"
        "\nSynthetic stale Agent copy.\n"
    ).encode()


def _environment(tmp_path: Path, home: Path, config: Path, data: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("QUANTIDE_") and key not in {"PYTHONPATH", "XDG_CONFIG_HOME"}
    }
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "QUANTIDE_CONFIG_HOME": str(config),
            "QUANTIDE_DATA_HOME": str(data),
            "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(ROOT),
        }
    )
    return env


def _run_cli(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "quantide.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _stale_diagnostic(payload: dict) -> dict:
    assert payload["ok"] is True
    assert payload["status"] == "CURRENT"
    matches = [item for item in payload["diagnostics"] if item.get("code") == "SKILL_OUTDATED"]
    assert len(matches) == 1
    return matches[0]


@pytest.mark.parametrize(
    ("skill_version", "plugin_api_version", "expected_found_skill", "expected_found_api"),
    [
        ("0.5.0", 1, "0.5.0", 1),
        (APP_VERSION, 0, APP_VERSION, 0),
    ],
    ids=["old-skill-version", "old-plugin-api-only"],
)
def test_doctor_and_migrate_check_warn_and_suggest_a_repair_cli(
    tmp_path: Path,
    skill_version: str,
    plugin_api_version: int,
    expected_found_skill: str,
    expected_found_api: int,
) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    config = tmp_path / "config"
    data = tmp_path / "data"
    target = home / "Agent Skills" / "Claude Skills"
    for directory in (home, work, config, data):
        directory.mkdir(parents=True)
    initialize_v1_profile(config, data_home=data)
    env = _environment(tmp_path, home, config, data)

    installed = _run_cli(work, env, "skill", "install", "--target", str(target), "--json")
    assert installed.returncode == 0, installed.stderr
    installed_payload = json.loads(installed.stdout)
    assert installed_payload["status"] == "INSTALLED"
    stale_file = target / SKILL_PATH
    stale_file.write_bytes(_old_copy(skill_version, plugin_api_version))

    payloads = {}
    for label, argv in (
        ("doctor", ("doctor", "--json")),
        ("migrate-check", ("migrate", "check", "--json")),
    ):
        completed = _run_cli(work, env, *argv)
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout)
        diagnostic = _stale_diagnostic(payload)
        assert diagnostic["found"] == expected_found_skill
        assert diagnostic["found_plugin_api"] == expected_found_api
        assert diagnostic["expected"] == APP_VERSION
        assert diagnostic["expected_plugin_api"] == PLUGIN_API_VERSION
        assert diagnostic["path"] == str(target / SKILL_ID)
        assert diagnostic["next"].startswith("millionaire skill install --target ")
        payloads[label] = (payload, diagnostic)

    next_command = payloads["doctor"][1]["next"]
    if os.name == "nt":
        expected_target = "'" + str(target).replace("'", "''") + "'"
        assert next_command == f"millionaire skill install --target {expected_target}"
        install_argv = ("skill", "install", "--target", str(target), "--json")
        repaired = _run_cli(work, env, *install_argv)
    else:
        parsed = shlex.split(next_command)
        assert parsed == ["millionaire", "skill", "install", "--target", str(target)]
        shim_dir = tmp_path / "bin"
        shim_dir.mkdir()
        shim = shim_dir / "millionaire"
        shim.write_text(
            "#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' -m quantide.cli "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        shell_env = {**env, "PATH": f"{shim_dir}{os.pathsep}{env.get('PATH', os.defpath)}"}
        repaired = subprocess.run(
            ["/bin/sh", "-c", next_command + " --json"],
            cwd=work,
            env=shell_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    assert repaired.returncode == 0, repaired.stderr
    repaired_payload = json.loads(repaired.stdout)
    assert repaired_payload["status"] == "UPDATED"
    assert repaired_payload["data"]["previous_skill_version"] == skill_version

    assert stale_file.read_bytes() == (ROOT / "quantide" / "skills" / SKILL_PATH).read_bytes()
    for argv in (("doctor", "--json"), ("migrate", "check", "--json")):
        completed = _run_cli(work, env, *argv)
        assert completed.returncode == 0, completed.stderr
        payload = json.loads(completed.stdout)
        assert payload["ok"] is True
        assert payload["status"] == "CURRENT"
        assert not any(item.get("code") == "SKILL_OUTDATED" for item in payload["diagnostics"])
