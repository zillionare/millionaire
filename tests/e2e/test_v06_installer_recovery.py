"""AC-5117: a migrated-but-unhealthy new version rolls back to the old runtime.

The installer migrates the database, switches ``current`` to the new version and
starts it, but the new service fails its versioned health check. The safe path
is not to leave ``current`` on the broken version: stop and confirm the new
service is stopped, rebuild the verified pre-migration backup into a controlled
replacement profile, prove the restored data and pairing, put the old runtime
back, and only report recovered when the old version's health passes.

This test drives the real installer template with a temporary managed prefix,
a frozen v1 profile copy, real ``backup``/``restore`` CLI processes and fake
service/runtime commands. It fails against the current template, which leaves
``current`` on the new version and never restores the old service.
"""

from __future__ import annotations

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

REPO = Path(__file__).resolve().parents[2]

FAKE = """#!/bin/sh
case " $* " in
  *" -m quantide.service.installer_apply_receipt "*) exec "$TEST_PYTHON" "$@";;
  *" -m quantide.service.installer_recovery "*) exec "$TEST_PYTHON" "$@";;
  *" -m quantide.service.installer_registration "*) exit "${REGISTRATION_EXIT:-0}";;
  *" -c "*)
    case "$*" in
      *os.replace*) exec "$TEST_PYTHON" -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$3" "$4";;
      *) exec "$TEST_PYTHON" "$@";;
    esac;;
  *" doctor --json "*) exec "$TEST_PYTHON" "$DOCTOR_STUB" "$QUANTIDE_CONFIG_HOME";;
  *" migrate check --json "*) exec "$TEST_PYTHON" "$CHECK_STUB" "$QUANTIDE_CONFIG_HOME";;
  *" backup "*)
    out=
    prev=
    for arg in "$@"; do
      if [ "$prev" = "--output" ]; then out=$arg; fi
      prev=$arg
    done
    exec "$TEST_PYTHON" -m quantide.cli backup --output "$out" --json;;
  *" restore "*)
    exec "$TEST_PYTHON" -m quantide.cli "$@";;
  *" migrate apply "*)
    exec "$TEST_PYTHON" "$APPLY_STUB" "$@";;
  *" service stop "*|*" service install "*|*" service uninstall "*) exit 0;;
  *" service start "*)
    # The new version's start fails; the old version's start succeeds.
    case "$0" in
      */versions/old/*) exit 0;;
      *) exit "${NEW_START_EXIT:-0}";;
    esac;;
  *" control "*|*" uninstall "*) exit 0;;
  *wait-for-service.py*)
    # New version health fails; old version health passes. $1 is the wait script.
    exec "$TEST_PYTHON" "$HEALTH_STUB" "$1";;
esac
exit 0
"""

CHECK_STUB = '''"""Report a pending migration for the real temp database version."""
import json
import sqlite3
import sys
from pathlib import Path

database = Path(sys.argv[1]) / "quantide.db"
with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as connection:
    version = connection.execute("pragma user_version").fetchone()[0]
print(json.dumps({
    "command": "migrate.check", "ok": False, "status": "MIGRATION_REQUIRED",
    "exit_code": 3,
    "data": {"db_schema": version, "target_db_schema": version + 1,
             "pending": [{"version": version + 1, "name": "v2_normalize_review_ledger"}]},
}))
sys.exit(3)
'''

DOCTOR_STUB = '''"""Report the real PRAGMA user_version of the profile as doctor JSON."""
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
print(json.dumps({
    "command": "doctor", "ok": True, "status": "CURRENT", "exit_code": 0,
    "data": {"db_schema": version, "target_db_schema": version, "pending": [],
             "database_present": True, "data_home_resolved": True},
}))
'''

APPLY_STUB = '''"""Apply the test-only v1 -> v2 migration via the real runner, then emit MIGRATED."""
import json
import sys
from pathlib import Path

from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
from quantide.migrations.runner import apply_migrations

args = sys.argv[1:]
config = Path(__import__("os").environ["QUANTIDE_CONFIG_HOME"])


def apply_v2(connection, context):
    connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
    connection.execute(
        "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
    )


def verify_v2(connection, context):
    return None


registry = PRODUCTION_REGISTRY.with_migration(
    Migration(2, "v2_normalize_review_ledger", compute_checksum("test-only-v2"), apply_v2, verify_v2)
)
apply_migrations(
    config / "quantide.db",
    registry=registry,
    lock_path=config / "quantide.db.migrate.lock",
    app_version="0.6.0",
)
print(json.dumps({
    "command": "migrate.apply", "ok": True, "status": "MIGRATED", "exit_code": 0,
    "data": {
        "backup_verified": True, "lock_acquired": True,
        "from_version": 1, "to_version": 2,
        "applied": ["v2_normalize_review_ledger"], "db_schema": 2,
        "source_modified": True, "pending": [],
    },
}))
'''

# The health stub receives the wait-for-service path as argv[1]; the fake service
# start already decided whether the new version started. This stub fails health
# for the new runtime and passes for the old one based on the current symlink.
HEALTH_STUB = '''"""Fail health for the new version; pass for the old version."""
import sys
from pathlib import Path

archive = Path(sys.argv[1]).parent
current = (archive.parent / "install" / "current").resolve()
sys.exit(0 if current.name == "old" else 1)
'''


def _build(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict]:
    archive = tmp_path / "archive"
    (archive / "runtime/bin").mkdir(parents=True)
    root = tmp_path / "install"
    old = root / "versions/old"
    old.mkdir(parents=True)
    (root / "current").symlink_to(old)
    (root / ".millionaire-install").write_text("fixture\n")
    (archive / "VERSION").write_text("test-successor\n")
    for name in ("install.sh", "uninstall.sh"):
        shutil.copy2(REPO / "scripts/packaging" / name, archive / name)
    for program in (
        archive / "millionaire",
        old / "millionaire",
        archive / "runtime/bin/python3.13",
    ):
        program.write_text(FAKE)
        program.chmod(0o755)
    old_runtime = old / "runtime/bin/python3.13"
    old_runtime.parent.mkdir(parents=True)
    shutil.copy2(archive / "runtime/bin/python3.13", old_runtime)
    check_stub = tmp_path / "check_stub.py"
    check_stub.write_text(CHECK_STUB)
    apply_stub = tmp_path / "apply_stub.py"
    apply_stub.write_text(APPLY_STUB)
    health_stub = tmp_path / "health_stub.py"
    health_stub.write_text(HEALTH_STUB)
    doctor_stub = tmp_path / "doctor_stub.py"
    doctor_stub.write_text(DOCTOR_STUB)
    profile = tmp_path / "profile"
    shutil.copytree(
        REPO / "tests/assets/upgrade/v06_v1_baseline",
        profile,
        ignore=shutil.ignore_patterns("expected.json"),
    )
    database = profile / "quantide.db"
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.defpath,
        "TEST_PYTHON": sys.executable,
        "CHECK_STUB": str(check_stub),
        "APPLY_STUB": str(apply_stub),
        "HEALTH_STUB": str(health_stub),
        "DOCTOR_STUB": str(doctor_stub),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MILLIONAIRE_INSTALL_ROOT": str(root),
        "MILLIONAIRE_BIN_DIR": str(tmp_path / "bin"),
        "MILLIONAIRE_BACKUP_ROOT": str(tmp_path / "backups"),
        "QUANTIDE_CONFIG_HOME": str(profile),
        "QUANTIDE_DATA_HOME": str(profile),
    }
    return archive, root, old, database, env


def _orders(database: Path) -> list[tuple]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT qtoid, asset, price FROM orders ORDER BY qtoid"
        ).fetchall()


def _user_version(database: Path) -> int:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute("pragma user_version").fetchone()[0]


def test_migrated_but_unhealthy_rolls_back_to_old_runtime(tmp_path: Path) -> None:
    archive, root, old, database, env = _build(tmp_path)
    source_orders = _orders(database)
    assert source_orders

    result = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    # The upgrade failed, but it must have restored the old runtime.
    assert result.returncode != 0
    assert (root / "current").resolve() == old
    # A real recovery is reported, not a "left on new version" dead end.
    assert "recovered" in result.stderr.lower()
    assert "current points at the new version" not in result.stderr
    # The migrated live database is preserved as evidence, not overwritten.
    assert _user_version(database) == 2

    # The installer rebuilt the backup into a controlled target and the old
    # runtime now serves that recovered profile: v1 with the original rows.
    marker = root / "recovery"
    candidates = sorted(p for p in marker.rglob("quantide.db") if p.is_file())
    assert candidates, f"no recovered profile under {marker}"
    recovered_db = candidates[0]
    assert _user_version(recovered_db) == 1
    assert _orders(recovered_db) == source_orders


def test_unregistrable_recovery_is_refused_before_switch_and_start(tmp_path: Path) -> None:
    """A platform that cannot persist the recovered roots must not claim recovery.

    The rebuilt profile is valid, but the service manager cannot register it
    (as on Linux systemd outside its durable base). The installer must refuse
    before switching ``current`` or starting any service, keep the migrated
    database as evidence, and never report the previous version as recovered.
    """
    archive, root, old, database, env = _build(tmp_path)
    env["REGISTRATION_EXIT"] = "1"

    result = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode != 0
    # No false recovery and no silent "left on new version".
    assert "previous version was recovered" not in result.stderr
    assert "cannot persist the recovered profile" in result.stderr
    # current was not switched and no old service was started.
    assert (root / "current").resolve() != old
    assert "Recovered profile" in result.stderr
    # The migrated database is preserved as evidence.
    assert _user_version(database) == 2
