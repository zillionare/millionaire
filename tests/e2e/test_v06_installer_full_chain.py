"""AC-5114 end-to-end: installer failure, then isolate-restore the backup.

One real installer template (``scripts/packaging/install.sh``), a temporary
managed prefix, fake service/runtime commands, a real v1 profile copy and real
``millionaire`` CLI processes. On a forced apply failure the installer keeps the
old ``current`` and stops; the backup it wrote is then restored with the real
``restore --bundle --target NEW`` CLI into a brand-new isolated root, and the old
business rows are read back with a real doctor and a direct SQLite check.

A tampered manifest and a forced restore-write failure are refused without
switching or starting anything, reporting the actual stage/path/result.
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

# The staged/old runtime fakes only touch the filesystem switch and service
# lifecycle; check/backup/apply/doctor are real CLI processes via TEST_PYTHON.
FAKE = """#!/bin/sh
case " $* " in
  *" -m quantide.service.installer_apply_receipt "*) exec "$TEST_PYTHON" "$@";;
  *" -c "*) exec "$TEST_PYTHON" -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$3" "$4";;
  *" doctor --json "*) exec "$TEST_PYTHON" -m quantide.cli doctor --json;;
  *" migrate check --json "*) exec "$TEST_PYTHON" "$CHECK_STUB" "$QUANTIDE_CONFIG_HOME";;
  *" backup "*)
    out=
    prev=
    for arg in "$@"; do
      if [ "$prev" = "--output" ]; then out=$arg; fi
      prev=$arg
    done
    exec "$TEST_PYTHON" -m quantide.cli backup --output "$out" --json;;
  *" migrate apply "*)
    # Force a real partial commit then a failing verify, so the receipt is a
    # genuine partial-commit from the production apply path.
    exec "$TEST_PYTHON" "$APPLY_FAIL_STUB" "$@";;
  *" service stop "*|*" service start "*|*" service install "*|*" service uninstall "*) exit 0;;
  *" control "*|*" uninstall "*) exit 0;;
  *wait-for-service.py*) exit 0;;
esac
exit 0
"""

# The production registry is v1-only, so the real CLI would report CURRENT for a
# v1 profile and never exercise the pending branch. This stub reports the same
# shape for the real database version but declares the next step pending.
CHECK_STUB = '''"""Report a pending migration for the real temp database version."""
import json
import sqlite3
import sys
from pathlib import Path

database = Path(sys.argv[1]) / "quantide.db"
with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as connection:
    version = connection.execute("pragma user_version").fetchone()[0]
print(
    json.dumps(
        {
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
    )
)
sys.exit(3)
'''

APPLY_FAIL_STUB = '''"""Run a real v1->v2 apply, then report a genuine partial commit."""
import sys
from pathlib import Path

from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
from quantide.migrations.runner import MigrationError, apply_migrations

args = sys.argv[1:]
backup_dir = Path(args[args.index("--backup-dir") + 1])
config = Path(__import__("os").environ["QUANTIDE_CONFIG_HOME"])


def apply_v2(connection, context):
    connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
    connection.execute(
        "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
    )


def verify_v2(connection, context):
    return None


def apply_v3(connection, context):
    connection.execute("CREATE INDEX idx_orders_qtoid_v3 ON orders(qtoid)")


def fail_v3(connection, context):
    raise AssertionError("simulated v3 verify failure")


registry = (
    PRODUCTION_REGISTRY.with_migration(
        Migration(2, "v2_normalize_review_ledger", compute_checksum("test-only-v2"), apply_v2, verify_v2)
    ).with_migration(
        Migration(3, "offline_v3", compute_checksum("test-only-v3"), apply_v3, fail_v3)
    )
)
try:
    apply_migrations(
        config / "quantide.db",
        registry=registry,
        lock_path=config / "quantide.db.migrate.lock",
        app_version="0.6.0",
    )
except MigrationError as error:
    import json

    print(
        json.dumps(
            {
                "command": "migrate.apply",
                "ok": False,
                "status": "FAILED",
                "exit_code": 5,
                "data": {
                    "backup_verified": True,
                    "lock_acquired": True,
                    "from_version": 1,
                    "to_version": error.stored_version or 1,
                    "applied": list(error.applied),
                    "db_schema": error.stored_version or 1,
                    "source_modified": bool(error.applied),
                    "rolled_back": True,
                    "failed_stage": error.stage,
                },
            }
        )
    )
    raise SystemExit(5)
print("unexpected success")
raise SystemExit(0)
'''


def _build(tmp_path: Path, *, tamper: str | None = None) -> tuple[Path, Path, Path, Path, Path, dict]:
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
    for program in (archive / "millionaire", old / "millionaire", archive / "runtime/bin/python3.13"):
        program.write_text(FAKE)
        program.chmod(0o755)
    apply_stub = tmp_path / "apply_fail_stub.py"
    apply_stub.write_text(APPLY_FAIL_STUB)
    check_stub = tmp_path / "check_stub.py"
    check_stub.write_text(CHECK_STUB)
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
        "APPLY_FAIL_STUB": str(apply_stub),
        "CHECK_STUB": str(check_stub),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MILLIONAIRE_INSTALL_ROOT": str(root),
        "MILLIONAIRE_BIN_DIR": str(tmp_path / "bin"),
        "MILLIONAIRE_BACKUP_ROOT": str(tmp_path / "backups"),
        "QUANTIDE_CONFIG_HOME": str(profile),
        "QUANTIDE_DATA_HOME": str(profile),
    }
    return archive, root, old, profile, database, env


def _orders(database: Path) -> list[tuple]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute("SELECT qtoid, asset, price FROM orders ORDER BY qtoid").fetchall()


def _user_version(database: Path) -> int:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute("pragma user_version").fetchone()[0]


def _backup_dirs(tmp_path: Path) -> list[Path]:
    root = tmp_path / "backups"
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def test_partial_commit_then_restore_isolated_old_data(tmp_path: Path) -> None:
    archive, root, old, profile, database, env = _build(tmp_path)
    source_orders = _orders(database)
    assert source_orders

    result = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )

    assert result.returncode != 0
    assert "partial commit" in result.stderr
    # The partial commit really left the source at v2 on disk.
    assert _user_version(database) == 2
    assert (root / "current").resolve() == old

    backups = _backup_dirs(tmp_path)
    assert backups, "installer must have written a backup before apply"
    bundle = backups[-1]

    # Rebuild the pre-migration data into a brand-new isolated target.
    target = tmp_path / "restored"
    restored = subprocess.run(
        [sys.executable, "-m", "quantide.cli", "restore",
         "--bundle", str(bundle), "--target", str(target), "--json"],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    payload = json.loads(restored.stdout)
    assert restored.returncode == 0, restored.stderr
    assert payload["status"] == "RESTORED"

    restored_db = target / "profile" / "quantide.db"
    assert restored_db.is_file()
    assert _user_version(restored_db) == 1
    assert _orders(restored_db) == source_orders

    # A real doctor on the restored profile reports CURRENT at v1.
    doctor = subprocess.run(
        [sys.executable, "-m", "quantide.cli", "doctor", "--json"],
        env={**env, "QUANTIDE_CONFIG_HOME": str(target / "profile"),
             "QUANTIDE_DATA_HOME": str(target / "profile")},
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    doc = json.loads(doctor.stdout)
    assert doctor.returncode == 0
    assert doc["status"] == "CURRENT"
    assert doc["data"]["db_schema"] == 1


def test_tampered_backup_manifest_is_refused_without_switch(tmp_path: Path) -> None:
    archive, root, old, profile, database, env = _build(tmp_path)
    before = database.read_bytes()

    result = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode != 0
    assert (root / "current").resolve() == old

    backups = _backup_dirs(tmp_path)
    assert backups
    bundle = backups[-1]
    # Corrupt the bundle manifest so the restore preflight refuses it.
    manifest = bundle / "bundle_manifest.json"
    manifest.write_text(manifest.read_text(encoding="utf-8")[:-40], encoding="utf-8")

    target = tmp_path / "restored"
    restored = subprocess.run(
        [sys.executable, "-m", "quantide.cli", "restore",
         "--bundle", str(bundle), "--target", str(target), "--json"],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    payload = json.loads(restored.stdout)
    assert restored.returncode != 0
    assert payload["ok"] is False
    assert not (target / "profile" / "quantide.db").exists()
    # Source stays at the post-partial-commit v2; current untouched.
    assert _user_version(database) == 2
    assert (root / "current").resolve() == old
    assert database.read_bytes() != before  # partial commit really wrote v2


def test_restore_into_occupied_target_is_refused_without_switch(tmp_path: Path) -> None:
    """A restore write that must not overwrite an existing target is refused.

    The installer already stopped without switching; the backup cannot be
    rebuilt into an occupied directory, so the restore reports failure and the
    source stays at the partial-commit version with ``current`` untouched.
    """
    archive, root, old, profile, database, env = _build(tmp_path)

    result = subprocess.run(
        ["sh", str(archive / "install.sh")],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode != 0
    assert (root / "current").resolve() == old

    backups = _backup_dirs(tmp_path)
    assert backups
    bundle = backups[-1]
    target = tmp_path / "restored"
    target.mkdir()
    (target / "occupied.txt").write_text("do not overwrite", encoding="utf-8")

    restored = subprocess.run(
        [sys.executable, "-m", "quantide.cli", "restore",
         "--bundle", str(bundle), "--target", str(target), "--json"],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False,
    )
    payload = json.loads(restored.stdout)
    assert restored.returncode != 0
    assert payload["ok"] is False
    # The occupied target is untouched and no profile was rebuilt there.
    assert (target / "occupied.txt").read_text(encoding="utf-8") == "do not overwrite"
    assert not (target / "profile").exists()
    assert (root / "current").resolve() == old
    assert _user_version(database) == 2
