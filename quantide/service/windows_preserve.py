r"""Preserve the installed old runtime before a Windows in-place upgrade.

A Windows in-place upgrade overwrites ``{app}\runtime`` with the new payload. To
make a pending migration recoverable, the *installed old runtime* must be copied
to a controlled ``previous-runtime`` directory **before** any file is
overwritten, and the copy must be proven to still run the *same* old version.

The proof is bound to four facts that must all agree:

1. the **source runtime** -- its own executor is probed first and must report a
   real, non-placeholder version;
2. the **copied runtime** -- the copy's executor must report exactly that version
   (a copy that resolves its version differently, e.g. from a sibling file it
   lost, is a mismatch, not a success);
3. the **executor** -- the copied executable must actually live inside the
   preserved tree (a symlink that escapes the target is not a real preservation);
4. the **exact version** -- empty/``0.0.0`` placeholders are refused.

Copy and publish are two separate steps so a failure can never leave a
half-copied runtime at the published path:

* the source is copied into a **private staging directory** this run creates
  under the target's parent (``mkdtemp`` with a unique name), so an interrupted
  copy only ever leaves files inside a directory this run can prove it owns;
* the staging payload is **published** to the target under an exclusive
  ``mkdir`` reservation: the reservation is atomic and refuses any intervening
  target, then the staged entries are moved into it (the whole-directory move is
  not a single atomic operation -- the reservation only guarantees the target
  path cannot be clobbered);
* before any cleanup the target is **identity-checked** against the exact
  directory this run published (``st_dev``/``st_ino``). If the path was replaced
  by another owner during the probe, it is left untouched -- the scene is kept,
  not recursively deleted.

The version proof runs the runtime's *own* executor in an isolated environment
(a neutral working directory, no inherited ``PYTHONPATH``/``PYTHONHOME``/user
site, ``PYTHONPATH`` pinned to the runtime root) and records which ``quantide``
module was actually imported. A runtime that silently falls back to a checkout or
developer environment reports a module outside its own tree and is refused, even
when the version number happens to match. The same isolation is used when the
preserved executor runs recovery CLI commands.

Cleanup is scoped to the target *this run created*; a pre-existing target is
never overwritten or removed. A failed preservation leaves no partial tree that a
caller could mistake for a preserved runtime.

Only existing filesystem primitives are used. On darwin the executable is a fake
runtime wrapper; the real Windows ``python.exe`` under the service account is a
separate (native) gap.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

_VERSION_PROBE = (
    "import json;"
    "import quantide;"
    "from quantide.config.branding import get_runtime_version;"
    "print(json.dumps({'app_version': get_runtime_version(),"
    " 'module_path': getattr(quantide, '__file__', '') or ''}))"
)

# Modules the recovery path needs to import from the preserved runtime.
RECOVERY_MODULES = ("quantide",)

_ORIGIN_PROBE = (
    "import importlib, json;"
    "import quantide;"
    "from quantide.config.branding import get_runtime_version;"
    "mods = {name: (getattr(importlib.import_module(name), '__file__', '') or '')"
    " for name in __REQUIRED__};"
    "print(json.dumps({'app_version': get_runtime_version(),"
    " 'module_path': getattr(quantide, '__file__', '') or '',"
    " 'modules': mods}))"
)

_PROBE_ENV_DROP = frozenset({"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE"})

VersionProbe = Callable[[Path], str]


class PreserveRefused(RuntimeError):
    """The old runtime could not be preserved; the caller must refuse."""

    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.stage = stage
        self.detail = detail


@dataclass(frozen=True)
class PreservedRuntime:
    """A proven copy of the installed old runtime, bound to its source version."""

    root: Path
    python: Path
    version: str
    source_python: Path | None = None
    source_version: str | None = None
    published_version: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": True,
            "root": str(self.root),
            "python": str(self.python),
            "version": self.version,
            "source_python": str(self.source_python) if self.source_python else None,
            "source_version": self.source_version,
            "published_version": self.published_version,
        }


def _usable_version(version: object) -> bool:
    return isinstance(version, str) and bool(version) and version != "0.0.0"


def _isolated_env(runtime_root: Path) -> dict[str, str]:
    """Return an environment that loads ``quantide`` only from ``runtime_root``.

    Inherited ``PYTHONPATH``/``PYTHONHOME``/user-site settings are dropped and
    ``PYTHONPATH`` is pinned to the runtime root, so a checkout or developer
    environment on the host cannot silently satisfy the import.
    """
    env = {key: value for key, value in os.environ.items() if key not in _PROBE_ENV_DROP}
    env["PYTHONPATH"] = str(runtime_root)
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _run_isolated(
    python: Path,
    argv: list[str],
    runtime_root: Path,
    *,
    timeout: float,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``python`` in a neutral cwd with ``quantide`` sourced from the runtime."""
    cwd = tempfile.mkdtemp(prefix="quantide-runtime-probe-")
    env = _isolated_env(runtime_root)
    if extra_env:
        env.update(extra_env)
    try:
        return subprocess.run(
            [str(python), *argv],
            capture_output=True,
            check=False,
            cwd=cwd,
            env=env,
            timeout=timeout,
        )
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def run_runtime_command(
    python: str | Path,
    argv: list[str],
    *,
    extra_env: Mapping[str, str] | None = None,
    timeout: float = 180,
) -> subprocess.CompletedProcess[bytes]:
    """Run a read-only command with ``quantide`` loaded from the runtime itself.

    Public counterpart to the version probe: the runtime's own executor runs in a
    neutral working directory with ``PYTHONPATH`` pinned to its root, so the
    command imports the runtime's ``quantide`` -- never a checkout, developer venv
    or newer module that happens to be importable on the host.
    """
    executable = Path(python)
    return _run_isolated(executable, argv, executable.parent, timeout=timeout, extra_env=extra_env)


def verify_runtime_origin(
    python: str | Path,
    *,
    expected_version: str,
    required_modules: tuple[str, ...] = RECOVERY_MODULES,
    timeout: float = 60,
) -> None:
    """Prove, at command time, that the runtime loads its own app at ``expected_version``.

    The recovery entry must not trust a caller's earlier preservation: the runtime
    can be emptied or replaced afterwards, and an empty runtime still borrows a
    developer checkout's ``quantide`` (same version number) through the host
    ``.pth``. This runs the runtime's own executor in the isolated environment and
    requires that:

    * ``quantide`` and every ``required_modules`` entry import from inside the
      runtime root (never a checkout or developer venv);
    * the runtime reports exactly ``expected_version`` (the receipt's version).

    A failure raises :class:`PreserveRefused`; the caller must refuse to install
    or activate the old service.
    """
    executable = Path(python)
    runtime_root = executable.parent
    if not executable.is_file():
        raise PreserveRefused("runtime-missing", "the preserved runtime is missing")
    argv = ["-c", _ORIGIN_PROBE.replace("__REQUIRED__", repr(list(required_modules)))]
    try:
        result = _run_isolated(executable, argv, runtime_root, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        raise PreserveRefused(
            "runtime-origin",
            f"the preserved runtime could not be probed: {type(error).__name__}",
        ) from None
    if result.returncode != 0:
        raise PreserveRefused(
            "runtime-origin", "the preserved runtime could not import its own application"
        )
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise PreserveRefused(
            "runtime-origin", "the preserved runtime did not report its origin"
        ) from None
    if not isinstance(payload, dict):
        raise PreserveRefused("runtime-origin", "the preserved runtime did not report its origin")
    version = payload.get("app_version")
    if not _usable_version(version) or version != expected_version:
        raise PreserveRefused(
            "runtime-origin",
            "the preserved runtime reports a different version than the receipt "
            f"({version!r} != {expected_version!r})",
        )
    if not _module_inside(payload.get("module_path"), runtime_root):
        raise PreserveRefused(
            "runtime-origin", "the preserved runtime did not load quantide from its own tree"
        )
    modules = payload.get("modules")
    if not isinstance(modules, dict):
        raise PreserveRefused("runtime-origin", "the preserved runtime did not report its modules")
    for name in required_modules:
        if not _module_inside(modules.get(name), runtime_root):
            raise PreserveRefused(
                "runtime-origin",
                f"the preserved runtime did not load {name} from its own tree",
            )


def _module_inside(module_path: object, runtime_root: Path) -> bool:
    """Whether the imported ``quantide`` module lives inside ``runtime_root``."""
    if not isinstance(module_path, str) or not module_path:
        return False
    return _inside(Path(module_path), runtime_root)


def _probe_version(python: Path) -> str:
    """Prove the runtime's own executor loads ``quantide`` from the runtime root."""
    runtime_root = python.parent
    result = _run_isolated(python, ["-c", _VERSION_PROBE], runtime_root, timeout=60)
    if result.returncode != 0:
        raise ValueError("the runtime did not report a version")
    payload = json.loads(result.stdout)
    version = payload.get("app_version") if isinstance(payload, dict) else None
    if not _usable_version(version):
        raise ValueError("the runtime reported no usable version")
    module_path = payload.get("module_path") if isinstance(payload, dict) else None
    if not _module_inside(module_path, runtime_root):
        raise ValueError("the runtime did not load quantide from its own tree")
    assert isinstance(version, str)
    return version


def _identity(path: Path) -> tuple[int, int] | None:
    """Return the exact ``(st_dev, st_ino)`` of ``path``, or ``None`` if it is gone."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


def _release_owned(path: Path, identity: tuple[int, int] | None) -> bool:
    """Remove ``path`` only while it is still the exact directory we created.

    ``identity`` is captured when this run creates the directory. If the path was
    replaced by another owner in the meantime, the identities differ and the path
    is left completely untouched -- its files are never recursively deleted.
    """
    if identity is None or _identity(path) != identity:
        return False
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError:
        return False
    return True


def _release_empty(path: Path, identity: tuple[int, int] | None) -> bool:
    """Remove a reservation only if it is still ours *and* empty."""
    if identity is None or _identity(path) != identity:
        return False
    try:
        os.rmdir(path)
    except OSError:
        return False
    return True


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _prove_source(origin: Path, executable: str, probe: VersionProbe) -> str:
    python = origin / executable
    if not python.is_file():
        raise PreserveRefused("source-executable", f"the installed old runtime has no {executable}")
    try:
        version = probe(python)
    except Exception as error:  # noqa: BLE001 - any probe failure is a refusal
        raise PreserveRefused(
            "source-probe",
            f"the installed old runtime could not prove its version: {type(error).__name__}",
        ) from None
    if not _usable_version(version):
        raise PreserveRefused(
            "source-probe", "the installed old runtime reported no usable version"
        )
    return version


def _prove_copy(destination: Path, executable: str, probe: VersionProbe, expected: str) -> str:
    python = destination / executable
    if not python.is_file():
        raise PreserveRefused("executable", f"the preserved runtime has no {executable}")
    if not _inside(python, destination):
        raise PreserveRefused(
            "executable", "the preserved executor resolves outside the preserved tree"
        )
    try:
        version = probe(python)
    except Exception as error:  # noqa: BLE001 - any probe failure is a refusal
        raise PreserveRefused(
            "probe",
            f"the preserved runtime could not prove it runs: {type(error).__name__}",
        ) from None
    if not _usable_version(version):
        raise PreserveRefused("probe", "the preserved runtime reported no usable version")
    if version != expected:
        raise PreserveRefused(
            "mismatch",
            "the preserved runtime reports a different version than the source "
            f"({version} != {expected}); refusing to claim it was preserved",
        )
    return version


def _prove_published(destination: Path, executable: str, probe: VersionProbe, expected: str) -> str:
    """Probe the *final* published path; a divergent version is a refusal.

    The success receipt must be bound to the version actually measured at the
    restore path (``previous-runtime``), not the private staging copy: a rename
    can expose an executor that resolves its version differently there.
    """
    python = destination / executable
    if not python.is_file():
        raise PreserveRefused("published-probe", f"the published runtime has no {executable}")
    if not _inside(python, destination):
        raise PreserveRefused(
            "published-probe",
            "the published executor resolves outside the published tree",
        )
    try:
        version = probe(python)
    except Exception as error:  # noqa: BLE001 - any probe failure is a refusal
        raise PreserveRefused(
            "published-probe",
            f"the published runtime could not prove it runs: {type(error).__name__}",
        ) from None
    if not _usable_version(version):
        raise PreserveRefused("published-probe", "the published runtime reported no usable version")
    if version != expected:
        raise PreserveRefused(
            "published-probe",
            "the published runtime reports a different version than the source "
            f"({version} != {expected}); refusing to claim it was preserved",
        )
    return version


def preserve_runtime(
    source: str | Path,
    target: str | Path,
    *,
    executable: str = "python.exe",
    probe: VersionProbe | None = None,
) -> PreservedRuntime:
    """Copy ``source`` to a fresh ``target`` and prove it is the same runtime.

    The source is copied into a private staging directory under the target's
    parent, the staged copy is proven to run the exact source version, and only
    then is it published to ``target`` with an exclusive rename. ``source`` must
    be the installed runtime directory and ``target`` must not yet exist (a fresh
    preservation, never an overwrite).

    A failed copy or proof only ever leaves files inside the private staging
    directory this run created; it is released by identity, and the published
    ``target`` never appears. A pre-existing or intervening target is never
    overwritten, and cleanup never recursively deletes a path this run does not
    still own (its ``st_dev``/``st_ino`` changed).
    """
    origin = Path(source)
    destination = Path(target)
    if not origin.is_dir():
        raise PreserveRefused("source", "the installed old runtime is missing")
    if destination.exists():
        raise PreserveRefused(
            "target", "the preservation target already exists; refusing to overwrite"
        )
    resolver = probe or _probe_version
    source_version = _prove_source(origin, executable, resolver)

    staging_root = _make_staging(destination)
    staging_id = _identity(staging_root)
    payload = staging_root / "payload"
    try:
        shutil.copytree(origin, payload, symlinks=True)
    except OSError as error:
        _release_owned(staging_root, staging_id)
        raise PreserveRefused(
            "copy", f"copying the old runtime failed: {type(error).__name__}"
        ) from None
    except Exception as error:  # noqa: BLE001 - any unexpected copy failure is a refusal
        _release_owned(staging_root, staging_id)
        raise PreserveRefused(
            "copy", f"preserving the old runtime failed: {type(error).__name__}"
        ) from None
    payload_id = _identity(payload)

    try:
        _prove_copy(payload, executable, resolver, source_version)
    except PreserveRefused:
        # Only the private staging directory is released; a target that appeared
        # during the proof is another owner's data and is left untouched.
        _release_owned(staging_root, staging_id)
        raise
    except Exception as error:  # noqa: BLE001 - any probe failure is a refusal
        _release_owned(staging_root, staging_id)
        raise PreserveRefused(
            "probe", f"the preserved runtime could not prove it runs: {type(error).__name__}"
        ) from None

    published_id = _publish(payload, destination, staging_root, staging_id, payload_id)
    try:
        published_version = _prove_published(destination, executable, resolver, source_version)
    except PreserveRefused:
        # The final path failed to prove the source version: release only the
        # exact directory this run published, then refuse. It must never reach
        # old-service install/start as if it were a preserved runtime.
        _release_owned(destination, published_id)
        raise
    except Exception as error:  # noqa: BLE001 - any probe failure is a refusal
        _release_owned(destination, published_id)
        raise PreserveRefused(
            "published-probe",
            f"the published runtime could not prove it runs: {type(error).__name__}",
        ) from None

    return PreservedRuntime(
        root=destination,
        python=destination / executable,
        version=published_version,
        source_python=origin / executable,
        source_version=source_version,
        published_version=published_version,
    )


def _make_staging(destination: Path) -> Path:
    """Create a private staging directory this run can prove it owns."""
    try:
        return Path(
            tempfile.mkdtemp(prefix=f".{destination.name}.staging-", dir=destination.parent)
        )
    except OSError as error:
        raise PreserveRefused(
            "stage", f"could not create a private staging directory: {type(error).__name__}"
        ) from None


def _publish(
    payload: Path,
    destination: Path,
    staging_root: Path,
    staging_id: tuple[int, int] | None,
    payload_id: tuple[int, int] | None,
) -> tuple[int, int] | None:
    """Exclusively publish the staged payload; never clobber an intervening target.

    ``os.mkdir(destination)`` is the documented exclusive primitive: it creates
    the directory atomically and raises :class:`FileExistsError` if *anything*
    already exists at that path -- unlike ``exists()`` + ``os.rename``, which on
    POSIX silently replaces an empty directory. The payload is then renamed into
    the reserved directory. The returned identity is the exact directory this run
    published, so a later release only removes what it owns.
    """
    try:
        destination.mkdir()
    except FileExistsError:
        _release_owned(staging_root, staging_id)
        raise PreserveRefused(
            "target",
            "the preservation target appeared during the proof; refusing to overwrite it",
        ) from None
    except OSError as error:
        _release_owned(staging_root, staging_id)
        raise PreserveRefused(
            "publish", f"reserving the preservation target failed: {type(error).__name__}"
        ) from None
    published_id = _identity(destination)
    if _identity(payload) != payload_id:
        # The private payload shell was swapped during the proof. Never move (and
        # later delete) another owner's files: refuse, remove only the empty
        # reservation we just made, and keep the whole staging scene in place.
        _release_owned(destination, published_id)
        raise PreserveRefused(
            "publish", "the private staging payload was replaced during the proof"
        )
    try:
        for entry in payload.iterdir():
            os.rename(entry, destination / entry.name)
    except OSError as error:
        _release_owned(destination, published_id)
        _release_owned(staging_root, staging_id)
        raise PreserveRefused(
            "publish", f"publishing the preserved runtime failed: {type(error).__name__}"
        ) from None
    # The payload shell and staging root are now empty; remove only what is ours.
    _release_empty(payload, payload_id)
    _release_empty(staging_root, staging_id)
    return published_id


__all__ = [
    "PreserveRefused",
    "PreservedRuntime",
    "VersionProbe",
    "preserve_runtime",
    "run_runtime_command",
]
