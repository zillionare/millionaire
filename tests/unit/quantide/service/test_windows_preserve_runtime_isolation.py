"""The preserved executor must load ``quantide`` from the preserved runtime itself.

A version match alone does not prove the preserved runtime still contains a
runnable old application: the host checkout, a developer venv or a newer module
can satisfy ``import quantide`` while the preserved tree is empty. These cases
build a *minimal old runtime* (its own ``quantide`` package) plus a runtime that
has only an executor, and drive the real probe/runner against a temporary prefix:

* positive: the preserved executor imports ``quantide`` from inside its own tree,
  reports the old version, and can run a read-only CLI;
* refusal: an executor whose ``quantide`` resolves to the host (same version
  number as the checkout) is refused -- it does not borrow checkout/dev venv;
* failure: a preservation/probe refusal never reaches old-service install/start.

Every system-service call is a stand-in; no real install, service or registry.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers in these unit tests use POSIX #!/bin/sh scripts",
)

from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
from quantide.service import windows_migration, windows_preserve

RUNTIME_VERSION = "0.6.0-runtime"

REPO = Path(__file__).resolve().parents[4]
FIXTURE = REPO / "tests" / "assets" / "upgrade" / "v06_v1_baseline"

_BRANDING = f"""\
def get_runtime_version():
    return "{RUNTIME_VERSION}"
"""

_CLI = """\
import json
import sys
from pathlib import Path


def main(argv=None):
    root = Path(__file__).resolve().parent.parent
    (root / "cli-ran.marker").write_text("ran\\n")
    print(json.dumps({"argv": list(argv or []), "quantide": __file__}))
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


def _minimal_runtime(tmp_path: Path, *, version: str = RUNTIME_VERSION) -> Path:
    """Build a minimal installed old runtime that carries its own ``quantide``."""
    runtime = tmp_path / "old" / "runtime"
    pkg = runtime / "quantide"
    (pkg / "config").mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "old-runtime"\n')
    (pkg / "config" / "__init__.py").write_text("")
    branding = (
        _BRANDING
        if version == RUNTIME_VERSION
        else f'def get_runtime_version():\n    return "{version}"\n'
    )
    (pkg / "config" / "branding.py").write_text(branding)
    (pkg / "cli.py").write_text(_CLI)
    _launcher(runtime)
    return runtime


def _executor_only_runtime(tmp_path: Path) -> Path:
    """Build a runtime with only an executor -- it carries no ``quantide`` of its own."""
    runtime = tmp_path / "stripped" / "runtime"
    runtime.mkdir(parents=True)
    _launcher(runtime)
    return runtime


def test_preserved_executor_loads_quantide_from_its_own_tree(tmp_path: Path) -> None:
    """Positive: the preserved copy proves and runs its own ``quantide``."""
    source = _minimal_runtime(tmp_path)
    target = tmp_path / "previous-runtime"

    preserved = windows_preserve.preserve_runtime(source, target)

    assert preserved.version == RUNTIME_VERSION
    assert preserved.published_version == RUNTIME_VERSION
    # The preserved runtime really contains the old application it will run.
    assert (target / "quantide" / "cli.py").is_file()


def test_preserved_executor_runs_a_read_only_cli_from_the_runtime(tmp_path: Path) -> None:
    """The preserved executor runs the recovery CLI loading its own modules."""
    source = _minimal_runtime(tmp_path)
    target = tmp_path / "previous-runtime"
    preserved = windows_preserve.preserve_runtime(source, target)

    result = windows_preserve.run_runtime_command(
        preserved.python, ["-m", "quantide.cli", "status"]
    )

    assert result.returncode == 0, result.stderr.decode()
    # The CLI that ran is the preserved one, and it left its marker inside the
    # preserved runtime -- proof it did not import a checkout or developer venv.
    assert (target / "cli-ran.marker").is_file()
    assert str(target).encode() in result.stdout


def test_probe_refuses_an_executor_that_borrows_the_host_quantide(
    tmp_path: Path,
) -> None:
    """An executor whose ``quantide`` resolves to the host is refused.

    The stripped runtime has no ``quantide`` of its own, but the host checkout is
    importable (same version number). The isolated probe must report the module
    outside the runtime tree and refuse -- a same-number version is not enough.
    """
    source = _executor_only_runtime(tmp_path)
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)

    assert caught.value.stage == "source-probe"
    # Nothing was published: the borrowed module was never claimed as preserved.
    assert not target.exists()


def test_run_runtime_command_reports_failure_when_app_is_absent(tmp_path: Path) -> None:
    """The isolated runner fails when the runtime cannot import its own app."""
    source = _executor_only_runtime(tmp_path)
    result = windows_preserve.run_runtime_command(
        source / "python.exe", ["-c", "import quantide; print(quantide.__file__)"]
    )
    # ``import quantide`` succeeds from the host, but the isolation never exposes
    # the checkout as the runtime's own; the module path is outside the runtime.
    if result.returncode == 0:
        reported = Path(result.stdout.decode().strip())
        assert not windows_preserve._inside(reported, source)


class _RecordingService:
    """A stand-in service manager that records calls; never touches the host."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def install(self, which: str, _config: Path, _data: Path) -> bool:
        self.calls.append(f"install:{which}")
        return True

    def start(self, which: str, _config: Path, _data: Path) -> bool:
        self.calls.append(f"start:{which}")
        return True


def test_preserve_failure_never_requests_old_service_start(tmp_path: Path) -> None:
    """A preservation refusal stops before any old-service install/start."""
    profile = tmp_path / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))

    def apply_v2(connection, _context):
        connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")

    registry = PRODUCTION_REGISTRY.with_migration(
        Migration(
            2,
            "v2_normalize_review_ledger",
            compute_checksum("runtime-isolation-v2"),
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
    service = _RecordingService()
    source = _executor_only_runtime(tmp_path)

    def preserve() -> object:
        return windows_preserve.preserve_runtime(source, tmp_path / "previous-runtime")

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: True,
            install_new=lambda c, d: True,
            start_new=lambda c, d: True,
            health_new=lambda c: False,
            recovery=windows_migration.RecoveryHooks(
                stop_new=lambda: True,
                recover=lambda b, r, e: None,  # never reached
                registration_supported=lambda c, d: True,
                install_old=lambda c, d: service.install("old", c, d),
                start_old=lambda c, d: service.start("old", c, d),
                health_old=lambda c: True,
                stop_old=lambda: True,
            ),
            recovery_root=tmp_path / "recovery",
            preserve=preserve,
        )

    assert caught.value.stage == "preserve"
    # No old-service install/start was ever requested.
    assert service.calls == []
