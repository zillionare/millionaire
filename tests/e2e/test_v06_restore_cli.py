"""Fresh-process acceptance for the user-facing ``millionaire restore`` command.

Each case runs the real CLI in a separate interpreter against real directories
under ``tmp_path``. A candidate bundle is published by the real ``backup``
command, the whole source profile is moved away, and only then is ``restore``
asked to rebuild a brand-new target. Exit codes and JSON are asserted as the
user sees them; the restored business rows are read independently of the
restore code.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from quantide.migrations import initialize_v1_profile

ORDER = ("review-acct", "000001.SZ", 1, 50.0, "o1")


def _profile(root: Path) -> tuple[Path, Path]:
    config = root / "config-home"
    data = root / "data-home"
    config.mkdir(parents=True)
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute("INSERT INTO app_state (id,runtime_mode) VALUES (1,'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            ORDER,
        )
    (config / "models").mkdir()
    (config / "models" / "ref.bin").write_bytes(b"MODEL-BYTES")
    return config, data


def _environment(root: Path, config: Path | None, data: Path | None) -> dict[str, str]:
    home = root / "home"
    home.mkdir(exist_ok=True)
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("QUANTIDE_") and key != "XDG_CONFIG_HOME"
    }
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if config is not None:
        environment["QUANTIDE_CONFIG_HOME"] = str(config)
    if data is not None:
        environment["QUANTIDE_DATA_HOME"] = str(data)
    return environment


def _run(root: Path, env: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "quantide.cli", *arguments],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(item.relative_to(root)): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def test_real_cli_restores_a_bundle_after_the_source_is_gone(tmp_path: Path) -> None:
    config, data = _profile(tmp_path)
    bundle = tmp_path / "bundle"
    target = tmp_path / "restored"
    env = _environment(tmp_path, config, data)

    backup = _run(tmp_path, env, "backup", "--output", str(bundle), "--json")
    assert backup.returncode == 0, backup.stdout + backup.stderr
    bundle_tree = _snapshot(bundle)

    # Remove every source root so the restore can only read the bundle.
    for directory in (config, data):
        directory.rename(directory.with_name(directory.name + "-gone"))

    completed = _run(
        tmp_path,
        env,
        "restore",
        "--bundle",
        str(bundle),
        "--target",
        str(target),
        "--json",
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["command"] == "restore"
    assert payload["status"] == "RESTORED"
    data_block = payload["data"]
    assert data_block["restored"] is True
    assert data_block["complete_backup"] is False
    assert data_block["restore_ready"] is False
    assert data_block["profile_layout"] == "separate"
    assert _snapshot(bundle) == bundle_tree
    assert not (config).exists() and not (data).exists()

    database = Path(data_block["config_home"]) / "quantide.db"
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT portfolio_id,asset,side,shares,qtoid FROM orders"
        ).fetchall() == [ORDER]
    assert (Path(data_block["config_home"]) / "models" / "ref.bin").read_bytes() == (b"MODEL-BYTES")

    doctor_env = _environment(
        tmp_path,
        Path(data_block["config_home"]),
        Path(data_block["data_home"]),
    )
    doctor = _run(tmp_path, doctor_env, "doctor", "--json")
    assert doctor.returncode == 0, doctor.stdout + doctor.stderr
    assert json.loads(doctor.stdout)["status"] == "CURRENT"


def test_real_cli_refuses_an_existing_target_without_writing(tmp_path: Path) -> None:
    config, data = _profile(tmp_path)
    bundle = tmp_path / "bundle"
    target = tmp_path / "restored"
    env = _environment(tmp_path, config, data)
    assert _run(tmp_path, env, "backup", "--output", str(bundle), "--json").returncode == 0
    target.mkdir()
    (target / "keep.txt").write_text("owner-content", encoding="utf-8")
    before = _snapshot(target)

    completed = _run(
        tmp_path,
        env,
        "restore",
        "--bundle",
        str(bundle),
        "--target",
        str(target),
        "--json",
    )

    assert completed.returncode == 2, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["diagnostics"][0]["code"] == "target_exists"
    assert _snapshot(target) == before


def test_real_cli_refuses_a_tampered_bundle_without_creating_the_target(
    tmp_path: Path,
) -> None:
    config, data = _profile(tmp_path)
    bundle = tmp_path / "bundle"
    target = tmp_path / "restored"
    env = _environment(tmp_path, config, data)
    assert _run(tmp_path, env, "backup", "--output", str(bundle), "--json").returncode == 0
    tampered = bundle / "profile_core" / "data_manifest.json"
    tampered.write_bytes(tampered.read_bytes() + b" ")

    completed = _run(
        tmp_path,
        env,
        "restore",
        "--bundle",
        str(bundle),
        "--target",
        str(target),
        "--json",
    )

    assert completed.returncode == 4, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["ok"] is False
    assert not target.exists()


def test_real_cli_text_output_names_the_scope_and_next_step(tmp_path: Path) -> None:
    config, data = _profile(tmp_path)
    bundle = tmp_path / "bundle"
    target = tmp_path / "restored"
    env = _environment(tmp_path, config, data)
    assert _run(tmp_path, env, "backup", "--output", str(bundle), "--json").returncode == 0

    completed = _run(
        tmp_path,
        env,
        "restore",
        "--bundle",
        str(bundle),
        "--target",
        str(target),
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "Millionaire restore" in completed.stdout
    assert "已恢复到全新空目录" in completed.stdout
    assert "complete_backup: False" in completed.stdout
    assert "QUANTIDE_CONFIG_HOME" in completed.stdout
    assert str(config) not in completed.stdout


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        (("restore", "--json"), "MISSING_BUNDLE"),
        (("restore", "--bundle", "PLACEHOLDER", "--json"), "MISSING_TARGET"),
    ],
)
def test_real_cli_missing_arguments_are_request_errors(
    arguments: tuple[str, ...], code: str, tmp_path: Path
) -> None:
    bundle = tmp_path / "bundle"
    resolved = tuple(str(bundle) if item == "PLACEHOLDER" else item for item in arguments)

    completed = _run(tmp_path, _environment(tmp_path, None, None), *resolved)

    assert completed.returncode == 2, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["diagnostics"][0]["code"] == code
