"""User-visible apply on an already-current v0.6 database is a no-op."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def test_apply_current_frozen_profile_is_an_offline_noop(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    profile = shutil.copytree(
        repo / "tests/assets/upgrade/v06_v1_baseline",
        tmp_path / "profile",
        ignore=shutil.ignore_patterns("expected.json"),
    )
    home = tmp_path / "home"
    home.mkdir()
    destination = tmp_path / "backup"

    def contents() -> dict[Path, bytes]:
        return {p.relative_to(profile): p.read_bytes() for p in profile.rglob("*") if p.is_file()}

    before = contents()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.cli",
            "migrate",
            "apply",
            "--backup-dir",
            str(destination),
            "--json",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(repo),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "QUANTIDE_CONFIG_HOME": str(profile),
            "QUANTIDE_DATA_HOME": str(profile),
            "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert contents() == before
    assert not destination.exists()
    assert result.returncode == 0, (result.stderr, result.stdout)
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["status"] == "CURRENT"
