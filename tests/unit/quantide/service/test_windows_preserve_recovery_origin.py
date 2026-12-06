"""The recovery command entry must prove its runtime before it runs anything.

``_run_preserved`` is the real recovery entry used to install/activate the old
service. Checking only that ``python`` is a file and the process returned ``0``
is not enough: an empty runtime (or one whose application files were removed
after preservation) can borrow the developer checkout's ``quantide`` -- the same
version number as the host -- and still exit ``0``. These cases pin that the
entry re-proves, at command time, that the runtime loads its own ``quantide`` at
the receipt's version, and refuses (without running install/activate) otherwise.

Only a temporary prefix and fake executors are used; every service-manager action
is a stand-in that records calls -- nothing is installed, started or touched.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from quantide.service import windows_upgrade
from quantide.service.windows_preserve import PreservedRuntime, preserve_runtime

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers in these unit tests use POSIX #!/bin/sh scripts",
)

FIXTURE = Path(__file__).resolve().parents[4] / "tests" / "assets" / "upgrade" / "v06_v1_baseline"

# Deliberately the host checkout's version: a same-number fallback must still be
# refused because the module does not come from the preserved tree.
HOST_VERSION = "0.6.0"

_CLI = """\
import sys
from pathlib import Path


def main(argv=None):
    argv = list(argv or [])
    root = Path(__file__).resolve().parent.parent
    (root / "cli-ran.marker").write_text("ran\\n")
    with (root / "manager_calls.txt").open("a") as calls:
        calls.write(" ".join(argv) + "\\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
"""


def _launcher(runtime_root: Path) -> Path:
    """Return a fake ``python.exe`` that delegates to the real interpreter."""
    python = runtime_root / "python.exe"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    return python


def _runtime_with_app(tmp_path: Path, *, version: str = HOST_VERSION) -> Path:
    """Build a minimal runtime that carries its own ``quantide`` package."""
    runtime = tmp_path / "old" / "runtime"
    pkg = runtime / "quantide"
    (pkg / "config").mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "old-runtime"\n')
    (pkg / "config" / "__init__.py").write_text("")
    (pkg / "config" / "branding.py").write_text(
        f'def get_runtime_version():\n    return "{version}"\n'
    )
    (pkg / "cli.py").write_text(_CLI)
    _launcher(runtime)
    return runtime


def _executor_only(tmp_path: Path) -> Path:
    """Build a runtime with only an executor -- no ``quantide`` of its own."""
    runtime = tmp_path / "empty" / "runtime"
    runtime.mkdir(parents=True)
    _launcher(runtime)
    return runtime


def test_recovery_entry_refuses_an_empty_runtime_that_borrows_the_host(
    tmp_path: Path,
) -> None:
    """The reviewer's bypass: empty runtime + real ``migrate check --help`` -> False."""
    runtime = _executor_only(tmp_path)
    receipt = PreservedRuntime(
        root=runtime,
        python=runtime / "python.exe",
        version=HOST_VERSION,
        source_version=HOST_VERSION,
        published_version=HOST_VERSION,
    )

    ok = windows_upgrade._run_preserved(
        receipt, ["-m", "quantide.cli", "migrate", "check", "--help"]
    )

    assert ok is False
    # The borrowed checkout CLI never ran: no marker, no manager call.
    assert not (runtime / "cli-ran.marker").exists()
    assert not (runtime / "manager_calls.txt").exists()


def test_recovery_entry_refuses_after_preserved_app_files_are_removed(
    tmp_path: Path,
) -> None:
    """A preserved receipt whose application files vanished must not install."""
    source = _runtime_with_app(tmp_path)
    target = tmp_path / "previous-runtime"
    preserved = preserve_runtime(source, target)
    assert preserved.version == HOST_VERSION
    # Simulate the preserved application becoming unusable after preservation.
    shutil.rmtree(target / "quantide")

    ok = windows_upgrade._install_old_preserved(tmp_path / "config", tmp_path / "data", preserved)

    assert ok is False
    # Zero service-manager calls: the install command never executed.
    assert not (target / "manager_calls.txt").exists()
    assert not (target / "cli-ran.marker").exists()


def test_recovery_entry_runs_a_read_only_cli_from_the_preserved_tree(
    tmp_path: Path,
) -> None:
    """Positive: a real preserved runtime runs its own read-only CLI."""
    source = _runtime_with_app(tmp_path)
    target = tmp_path / "previous-runtime"
    preserved = preserve_runtime(source, target)

    ok = windows_upgrade._run_preserved(
        preserved, ["-m", "quantide.cli", "migrate", "check", "--help"]
    )

    assert ok is True
    # The CLI that ran is the preserved one (its marker is inside the target).
    assert (target / "cli-ran.marker").is_file()
    assert (target / "manager_calls.txt").read_text().strip() == "migrate check --help"


def test_recovery_refusal_never_starts_the_old_service(tmp_path: Path) -> None:
    """When the preserved runtime cannot be proven, no old start is requested."""
    from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
    from quantide.service import windows_migration

    profile = tmp_path / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))

    def apply_v2(connection, _context):
        connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")

    registry = PRODUCTION_REGISTRY.with_migration(
        Migration(
            2,
            "v2_normalize_review_ledger",
            compute_checksum("recovery-origin-v2"),
            apply_v2,
            lambda connection, context: None,
        )
    )
    plan = windows_migration.MigrationPlan(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "backup",
        registry=registry,
    )
    source = _runtime_with_app(tmp_path)
    target = tmp_path / "previous-runtime"
    preserved = preserve_runtime(source, target)
    shutil.rmtree(target / "quantide")

    started: list[str] = []

    hooks = windows_migration.RecoveryHooks(
        stop_new=lambda: True,
        recover=lambda b, r, e: windows_migration.recover_profile(b, r, e),
        registration_supported=lambda c, d: True,
        install_old=lambda c, d: False,
        start_old=lambda c, d: started.append("start") or True,
        health_old=lambda c: True,
        stop_old=lambda: True,
        preserved=preserved,
        install_old_preserved=windows_upgrade._install_old_preserved,
        health_old_preserved=windows_upgrade._health_old_preserved,
    )

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: True,
            install_new=lambda c, d: True,
            start_new=lambda c, d: True,
            health_new=lambda c: False,
            recovery=hooks,
            recovery_root=tmp_path / "recovery",
        )

    assert caught.value.stage == "recovery-install"
    assert started == []
    assert not (target / "manager_calls.txt").exists()
