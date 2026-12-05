"""Installer failure reporting matches the stage that actually ran.

The trap must not tear down or reinstall a service this run never touched, and a
failed old-service restart must be reported as a failure instead of being
presented as a completed recovery.

The apply stage is driven by ``quantide.service.installer_apply_receipt``: it
parses the staged ``migrate apply`` JSON, then re-reads the real database
through the runtime that would start (staged runtime for ``migrated``, previous
runtime for ``rolled-back``). These fixtures therefore emit contract-valid
receipts and a real temporary database at the version the receipt claims, so a
switch can only happen when the on-disk state actually matches.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX archive installer")

V2_NAME = "v2_normalize_review_ledger"

# A contract-valid migrated receipt: exit 0, MIGRATED, one applied step, the
# database at v2 and no pending work. The helper still re-reads the disk.
MIGRATED = json.dumps(
    {
        "command": "migrate.apply",
        "ok": True,
        "status": "MIGRATED",
        "exit_code": 0,
        "data": {
            "backup_verified": True,
            "lock_acquired": True,
            "from_version": 1,
            "to_version": 2,
            "applied": [V2_NAME],
            "db_schema": 2,
            "source_modified": True,
            "pending": [],
        },
    }
)

# A partial commit: exit 5, FAILED, the first step committed (v2 on disk) while a
# later step failed. ``rolled_back`` refers only to the failing step.
PARTIAL = json.dumps(
    {
        "command": "migrate.apply",
        "ok": False,
        "status": "FAILED",
        "exit_code": 5,
        "data": {
            "backup_verified": True,
            "lock_acquired": True,
            "from_version": 1,
            "to_version": 2,
            "applied": [V2_NAME],
            "db_schema": 2,
            "source_modified": True,
            "rolled_back": True,
            "failed_stage": "verify",
        },
    }
)

# A clean rollback: exit 5, nothing committed, database still at v1.
ROLLED_BACK = json.dumps(
    {
        "command": "migrate.apply",
        "ok": False,
        "status": "FAILED",
        "exit_code": 5,
        "data": {
            "backup_verified": True,
            "lock_acquired": True,
            "from_version": 1,
            "to_version": 1,
            "applied": [],
            "db_schema": 1,
            "source_modified": False,
            "rolled_back": True,
        },
    }
)

DOCTOR_STUB = '''"""Report the real PRAGMA user_version of the temp profile as doctor JSON."""
import json
import sqlite3
import sys
from pathlib import Path

database = Path(sys.argv[1]) / "quantide.db"
try:
    with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as connection:
        version = connection.execute("pragma user_version").fetchone()[0]
except Exception:
    sys.exit(3)
print(
    json.dumps(
        {
            "command": "doctor",
            "ok": True,
            "status": "CURRENT",
            "exit_code": 0,
            "data": {
                "db_schema": version,
                "target_db_schema": version,
                "pending": [],
                "database_present": True,
                "data_home_resolved": True,
            },
        }
    )
)
'''

UPGRADE_STUB = '''"""Apply the test-only v1 -> v2 migration to a disposable temp profile."""
import sys
from pathlib import Path

from tests.unit.quantide.data.test_v06_baseline_upgrade import _upgrade

_upgrade(Path(sys.argv[1]))
'''

CHECK_STUB = '''"""Emit a contract-valid migrate.check receipt for the temp profile."""
import json
import sqlite3
import sys
from pathlib import Path

config = Path(sys.argv[1])
mode = sys.argv[2]
database = config / "quantide.db"
with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as connection:
    version = connection.execute("pragma user_version").fetchone()[0]
if mode == "current":
    payload = {
        "command": "migrate.check",
        "ok": True,
        "status": "CURRENT",
        "exit_code": 0,
        "data": {
            "db_schema": version,
            "target_db_schema": version,
            "pending": [],
        },
    }
    code = 0
else:
    payload = {
        "command": "migrate.check",
        "ok": False,
        "status": "MIGRATION_REQUIRED",
        "exit_code": 3,
        "data": {
            "db_schema": version,
            "target_db_schema": version + 1,
            "pending": [{"version": version + 1, "name": "v2_normalize_review_ledger"}],
        },
    }
    code = 3
print(json.dumps(payload))
sys.exit(code)
'''

BACKUP_STUB = '''"""Create a real candidate bundle at --output and emit its receipt."""
import json
import sys
from pathlib import Path

from quantide.migrations.backup_bundle import create_profile_bundle

config_home, data_home, output = map(Path, sys.argv[1:4])
manifest = create_profile_bundle(config_home, data_home, output)
summary = manifest.summary()
print(
    json.dumps(
        {
            "command": "backup",
            "ok": True,
            "status": "VERIFIED",
            "exit_code": 0,
            "data": {
                "scope": summary["scope"],
                "bundle_version": summary["bundle_version"],
                "complete_backup": False,
                "restore_ready": False,
                "output": str(output),
                "versions": summary["versions"],
                "core_files": summary["core_files"],
                "verified": True,
            },
        }
    )
)
'''

FAKE = """#!/bin/sh
case " $* " in
  *" -m quantide.service.installer_apply_receipt "*) exec "$TEST_PYTHON" "$@";;
esac
printf '%s %s\\n' "$0" "$*" >> "$OPS"
case " $* " in
  *" doctor --json "*) exec "$TEST_PYTHON" "$DOCTOR_STUB" "$QUANTIDE_CONFIG_HOME";;
  *" migrate check "*)
    if [ -n "${CHECK_DIR:-}" ]; then mkdir -p "$CHECK_DIR"; fi
    if [ -n "${CHECK_EMPTY:-}" ]; then exit 0; fi
    if [ -n "${CHECK_CORRUPT:-}" ]; then
      printf '%s\n' "${CHECK_CORRUPT}"
      exit 0
    fi
    case "${CHECK_EXIT:-0}" in
      0) exec "$TEST_PYTHON" "$CHECK_STUB" "$QUANTIDE_CONFIG_HOME" current;;
      3) exec "$TEST_PYTHON" "$CHECK_STUB" "$QUANTIDE_CONFIG_HOME" pending;;
      *) exit "${CHECK_EXIT}";;
    esac;;
  *" migrate apply "*)
    if [ "${APPLY_UPGRADE:-0}" = "1" ]; then
      "$TEST_PYTHON" "$UPGRADE_STUB" "$QUANTIDE_CONFIG_HOME" || exit 40
    fi
    if [ "${APPLY_LOSE_ROW:-}" = "o1" ]; then
      "$TEST_PYTHON" -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("delete from orders where qtoid=?", (sys.argv[2],)); c.commit(); c.close()' "$QUANTIDE_CONFIG_HOME/quantide.db" "o1" || exit 41
    fi
    [ -n "${APPLY_OUT:-}" ] && printf '%s\\n' "$APPLY_OUT"
    exit "${APPLY_EXIT:-0}";;
  *" backup "*)
    if [ -n "${BACKUP_EMPTY:-}" ]; then
      exit "${BACKUP_EXIT:-0}"
    fi
    if [ -n "${BACKUP_EXIT:-}" ] && [ "${BACKUP_EXIT}" != 0 ]; then
      for arg in "$@"; do
        case "$arg" in
          */*) [ -n "${CREATE_BACKUP_DIR:-}" ] && mkdir -p "$arg" ;;
        esac
      done
      exit "${BACKUP_EXIT}"
    fi
    out=
    prev=
    for arg in "$@"; do
      if [ "$prev" = "--output" ]; then out=$arg; fi
      prev=$arg
    done
    "$TEST_PYTHON" "$BACKUP_STUB" "$QUANTIDE_CONFIG_HOME" "$QUANTIDE_DATA_HOME" "$out" || exit 42
    exit 0;;
  *" service stop "*)
    case "$0" in
      */current/*) exit "${STOP_CURRENT_EXIT:-${STOP_EXIT:-0}}";;
    esac
    exit "${STOP_EXIT:-0}";;
  *" service start "*) exit "${START_EXIT:-0}";;
  *wait-for-service.py*) exit "${WAIT_EXIT:-0}";;
  *" -c "*)
    case "$*" in
      *os.replace*) exec "$TEST_PYTHON" -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$3" "$4";;
      *) exec "$TEST_PYTHON" "$@";;
    esac;;
esac
exit 0
"""


def _install(tmp_path: Path, **behaviour: str):
    repo = Path(__file__).resolve().parents[2]
    archive = tmp_path / "archive"
    (archive / "runtime/bin").mkdir(parents=True)
    root = tmp_path / "install"
    old = root / "versions/old"
    old.mkdir(parents=True)
    (root / "current").symlink_to(old)
    (root / ".millionaire-install").write_text("fixture\n")
    (archive / "VERSION").write_text("test-successor\n")
    for name in ("install.sh", "uninstall.sh"):
        shutil.copy2(repo / "scripts/packaging" / name, archive / name)
    for program in (
        archive / "millionaire",
        old / "millionaire",
        archive / "runtime/bin/python3.13",
    ):
        program.write_text(FAKE)
        program.chmod(0o755)
    doctor_stub = tmp_path / "doctor_stub.py"
    doctor_stub.write_text(DOCTOR_STUB)
    upgrade_stub = tmp_path / "upgrade_stub.py"
    upgrade_stub.write_text(UPGRADE_STUB)
    backup_stub = tmp_path / "backup_stub.py"
    backup_stub.write_text(BACKUP_STUB)
    check_stub = tmp_path / "check_stub.py"
    check_stub.write_text(CHECK_STUB)
    profile = tmp_path / "profile"
    shutil.copytree(
        repo / "tests/assets/upgrade/v06_v1_baseline",
        profile,
        ignore=shutil.ignore_patterns("expected.json"),
    )
    database = profile / "quantide.db"
    log = tmp_path / "operations.log"
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.defpath,
        "OPS": str(log),
        "TEST_PYTHON": sys.executable,
        "DOCTOR_STUB": str(doctor_stub),
        "UPGRADE_STUB": str(upgrade_stub),
        "BACKUP_STUB": str(backup_stub),
        "CHECK_STUB": str(check_stub),
        "PYTHONPATH": str(repo),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MILLIONAIRE_INSTALL_ROOT": str(root),
        "MILLIONAIRE_BIN_DIR": str(tmp_path / "bin"),
        "MILLIONAIRE_BACKUP_ROOT": str(tmp_path / "backups"),
        "QUANTIDE_CONFIG_HOME": str(profile),
        "QUANTIDE_DATA_HOME": str(profile),
        **behaviour,
    }
    return archive, root, old, database, log, env


def _run(archive: Path, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _user_version(database: Path) -> int:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute("pragma user_version").fetchone()[0]


def test_check_failure_leaves_service_and_current_untouched(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(tmp_path, CHECK_EXIT="4")
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text().splitlines()
    assert result.returncode != 0
    assert len(calls) == 1 and "migrate check" in calls[0], calls
    assert "service" not in " ".join(calls) and "control" not in " ".join(calls)
    assert "stage=check" in result.stderr
    assert "restored" not in result.stderr.lower()
    assert "left untouched" in result.stderr
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_empty_check_receipt_does_not_take_current_shortcut(tmp_path: Path) -> None:
    """Exit 0 with no check JSON must not switch as if the profile were CURRENT."""
    archive, root, old, database, log, env = _install(tmp_path, CHECK_EMPTY="1")
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "stage=check" in result.stderr
    assert " backup " not in calls and " migrate apply " not in calls
    assert "/current/millionaire service start" not in calls
    assert "control --install" not in calls
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_corrupt_check_receipt_does_not_take_current_shortcut(tmp_path: Path) -> None:
    """A non-JSON check body with exit 0 must not authorize the CURRENT switch."""
    archive, root, old, database, log, env = _install(tmp_path, CHECK_CORRUPT="not-json")
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "stage=check" in result.stderr
    assert " migrate apply " not in calls
    assert "control --install" not in calls
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_backup_failure_reports_failed_old_restart_honestly(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path, CHECK_EXIT="3", BACKUP_EXIT="5", START_EXIT="1"
    )
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "stage=backup" in result.stderr
    assert "could not be restarted" in result.stderr
    assert "start the previous service manually" in result.stderr
    assert "restored" not in result.stderr.lower()
    assert "backups/test-successor." in result.stderr
    # The old service was stopped and a restart was attempted, but the new
    # runtime was never installed, started or activated.
    assert "/versions/old/millionaire service stop" in calls
    assert "/versions/old/millionaire service start" in calls
    assert "/current/millionaire service install" not in calls
    assert "/current/millionaire service start" not in calls
    assert "control --install" not in calls
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_backup_failure_after_successful_old_restart(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path, CHECK_EXIT="3", BACKUP_EXIT="5", START_EXIT="0"
    )
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    assert result.returncode != 0
    assert "previous service was restarted" in result.stderr
    assert "restored" not in result.stderr.lower()
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_backup_failure_does_not_claim_absent_backup_dir(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(tmp_path, CHECK_EXIT="3", BACKUP_EXIT="5")

    result = _run(archive, env, tmp_path)

    assert result.returncode != 0
    assert "present but not verified" not in result.stderr
    assert "no completed backup was produced" in result.stderr


def test_backup_failure_reports_partial_backup_dir_without_claiming_absence(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path, CHECK_EXIT="3", BACKUP_EXIT="5", CREATE_BACKUP_DIR="1"
    )

    result = _run(archive, env, tmp_path)

    assert result.returncode != 0
    assert "present but not verified" in result.stderr
    assert "no completed backup was produced" not in result.stderr


def test_stop_failure_does_not_reinstall_or_switch(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(tmp_path, CHECK_EXIT="3", STOP_EXIT="1")
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "stage=stop" in result.stderr
    assert "left as-is" in result.stderr
    assert "/versions/old/millionaire service stop" in calls
    assert "service start" not in calls
    assert "control --install" not in calls
    assert " backup " not in calls
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_partial_commit_never_switches_or_starts_a_service(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path, CHECK_EXIT="3", APPLY_EXIT="5", APPLY_OUT=PARTIAL, APPLY_UPGRADE="1"
    )

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "stage=apply" in result.stderr and "partial commit" in result.stderr
    assert "intermediate version" in result.stderr
    assert "data restore: not attempted" in result.stderr
    assert "could not be restarted" not in result.stderr
    assert "previous service was restarted" not in result.stderr
    # The real partial commit left the database at v2 on disk.
    assert _user_version(database) == 2
    # The new runtime was never installed, started or activated.
    assert "/current/millionaire service install" not in calls
    assert "/current/millionaire service start" not in calls
    assert "control --install" not in calls
    assert (root / "current").resolve() == old


def test_unverified_backup_receipt_does_not_reach_apply(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path,
        CHECK_EXIT="3",
        BACKUP_EMPTY="1",
        APPLY_EXIT="5",
        APPLY_OUT=ROLLED_BACK,
    )
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "stage=backup" in result.stderr
    assert " migrate apply " not in calls
    assert "/versions/old/millionaire service start" in calls
    assert "previous service was restarted" in result.stderr
    assert (root / "current").resolve() == old
    assert database.read_bytes() == before


def test_clean_rollback_with_real_backup_restarts_old(tmp_path: Path) -> None:
    """A real, matching backup + untouched profile authorizes the old restart."""
    archive, root, old, database, log, env = _install(
        tmp_path, CHECK_EXIT="3", APPLY_EXIT="5", APPLY_OUT=ROLLED_BACK
    )
    before = database.read_bytes()

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "rolled back" in result.stderr
    assert "backup still matches the live profile" in result.stderr
    assert "/versions/old/millionaire service start" in calls
    assert "previous service was restarted" in result.stderr
    assert (root / "current").resolve() == old
    assert _user_version(database) == 1
    assert database.read_bytes() == before


def test_clean_rollback_after_losing_business_row_is_not_restarted(tmp_path: Path) -> None:
    """A row lost after a real backup makes the profile no longer match it.

    This is the reviewer's rollback-facts counterexample: a real backup, then
    ``orders.o1`` deleted, then a clean-rollback receipt. The version is still
    v1 and the old doctor says CURRENT, but the business digest no longer
    matches the backup, so the old service must not be restarted.
    """
    archive, root, old, database, log, env = _install(
        tmp_path,
        CHECK_EXIT="3",
        APPLY_EXIT="5",
        APPLY_OUT=ROLLED_BACK,
        APPLY_LOSE_ROW="o1",
    )

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "recovery unconfirmed" in result.stderr
    assert "was NOT restarted" in result.stderr
    assert "/versions/old/millionaire service start" not in calls
    assert (root / "current").resolve() == old
    assert _user_version(database) == 1
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM orders WHERE qtoid = 'o1'").fetchone()[0] == 0
        )


def test_successful_migration_switches_and_starts_new_service(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path,
        CHECK_EXIT="3",
        APPLY_EXIT="0",
        APPLY_OUT=MIGRATED,
        APPLY_UPGRADE="1",
        WAIT_EXIT="0",
    )

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode == 0, result.stderr
    assert " migrate apply " in calls
    # The staged doctor stub confirmed the real v2 database before switching.
    assert " doctor --json" in calls
    assert _user_version(database) == 2
    assert (root / "current").resolve() != old
    assert "control --install" in calls


def test_activation_failure_without_rebuildable_backup_stays_stopped(tmp_path: Path) -> None:
    """If the backup cannot be rebuilt, keep evidence, stop, and don't fake recovery.

    The stage fixture has no real rebuild path, so recovery is unconfirmed. The
    installer must keep the migrated database as evidence, leave no service
    running, and never start the old program against the intermediate schema.
    """
    archive, root, old, database, log, env = _install(
        tmp_path,
        CHECK_EXIT="3",
        APPLY_EXIT="0",
        APPLY_OUT=MIGRATED,
        APPLY_UPGRADE="1",
        WAIT_EXIT="1",
    )

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "recovery could not be confirmed" in result.stderr
    assert "kept as evidence" in result.stderr
    # No old service started against the migrated database.
    assert "/versions/old/millionaire service start" not in calls
    assert _user_version(database) == 2
    # A confirmed recovery is never claimed when it did not happen.
    assert "previous version was recovered" not in result.stderr


def test_migrated_receipt_with_stale_disk_is_refused(tmp_path: Path) -> None:
    """A migrated receipt that claims v2 while disk is still v1 must not switch.

    This is the reviewer's disk-confirm counterexample: exit 0 plus a valid
    receipt is not enough. The helper re-reads the real database through the
    staged runtime, sees v1, and the installer keeps the old current and does
    not start any service.
    """
    archive, root, old, database, log, env = _install(
        tmp_path,
        CHECK_EXIT="3",
        APPLY_EXIT="0",
        APPLY_OUT=MIGRATED,
        APPLY_UPGRADE="0",
        WAIT_EXIT="0",
    )

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert _user_version(database) == 1
    assert " doctor --json" in calls
    assert "storage outcome unconfirmed" in result.stderr
    assert "/current/millionaire service start" not in calls
    assert "control --install" not in calls
    assert (root / "current").resolve() == old


def test_activation_failure_with_failed_stop_is_not_reported_as_stopped(tmp_path: Path) -> None:
    archive, root, old, database, log, env = _install(
        tmp_path,
        CHECK_EXIT="3",
        APPLY_EXIT="0",
        APPLY_OUT=MIGRATED,
        APPLY_UPGRADE="1",
        WAIT_EXIT="1",
        STOP_CURRENT_EXIT="1",
    )

    result = _run(archive, env, tmp_path)

    calls = log.read_text()
    assert result.returncode != 0
    assert "could not be stopped" in result.stderr
    # It must not claim recovery or that the service is stopped when the stop failed.
    assert "previous version was recovered" not in result.stderr
    # The old program was never restarted against the migrated database.
    assert "/versions/old/millionaire service start" not in calls
    assert _user_version(database) == 2
