"""An upgrade cannot activate a staged runtime after a failed cold backup."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name == "nt", reason="POSIX archive installer")
def test_backup_failure_keeps_old_current_and_database(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[2]
    archive = tmp_path / "archive"
    runtime_bin = archive / "runtime/bin"
    runtime_bin.mkdir(parents=True)
    root = tmp_path / "install"
    old = root / "versions/old"
    old.mkdir(parents=True)
    (root / "current").symlink_to(old)
    (root / ".millionaire-install").write_text("fixture\n")
    (archive / "VERSION").write_text("test-successor\n")
    for name in ("install.sh", "uninstall.sh"):
        shutil.copy2(repo / "scripts/packaging" / name, archive / name)
    # Only the filesystem switch is real; all service and CLI operations are doubles.
    log = tmp_path / "operations.log"
    fake = """#!/bin/sh
case " $* " in
  *" -m quantide.service.installer_apply_receipt "*) exec "$TEST_PYTHON" "$@";;
esac
printf '%s %s\\n' "$0" "$*" >> "$OPS"
case " $* " in
  *" migrate check "*) echo '{"command":"migrate.check","ok":false,"status":"MIGRATION_REQUIRED","exit_code":3,"data":{"db_schema":1,"target_db_schema":2,"pending":[{"version":2}]},"diagnostics":[]}'; exit 3;;
  *" backup "*) echo '{"command":"backup","ok":false,"status":"ERROR","exit_code":5,"diagnostics":[{"code":"WRITE_FAILED"}]}'; exit 5;;
  *" -c "*) exec "$TEST_PYTHON" -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$3" "$4";;
esac
exit 0
"""
    for program in (archive / "millionaire", old / "millionaire", runtime_bin / "python3.13"):
        program.write_text(fake)
        program.chmod(0o755)
    source = repo / "tests/assets/upgrade/v06_v1_baseline"
    profile = tmp_path / "profile"
    shutil.copytree(source, profile, ignore=shutil.ignore_patterns("expected.json"))
    database = profile / "quantide.db"
    before = database.read_bytes()
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.defpath,
        "OPS": str(log),
        "TEST_PYTHON": sys.executable,
        "PYTHONPATH": str(repo),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MILLIONAIRE_INSTALL_ROOT": str(root),
        "MILLIONAIRE_BIN_DIR": str(tmp_path / "bin"),
        "QUANTIDE_CONFIG_HOME": str(profile),
        "QUANTIDE_DATA_HOME": str(profile),
    }
    result = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    calls = log.read_text()
    assert " backup " in calls, calls
    assert result.returncode != 0
    assert " migrate apply " not in calls and "/current/millionaire service start" not in calls
    assert (root / "current").resolve() == old and database.read_bytes() == before
