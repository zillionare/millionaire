r"""Windows (Inno Setup) upgrade preflight and strict health.

The POSIX installer runs ``check -> stop -> backup -> apply -> switch -> start ->
strict health``. Windows must reuse the *same* bundled runtime and the *same*
verdict helpers. Two correctness rules from the review drive this module:

1. **Judge with the candidate runtime, never the old one.** ``PrepareToInstall``
   runs before ``{app}`` is overwritten, so the installed ``{app}\\runtime`` is
   still the *previous* release. A v1 database is ``CURRENT`` to the old runtime
   but ``MIGRATION_REQUIRED`` to a successor. The preflight therefore runs the
   staged **candidate** runtime (``--candidate-python``) and refuses if it cannot
   prove the candidate is a real, distinct runtime.
2. **Inspect the profile the service actually selects.** The config/data roots
   are read read-only from the existing WinSW ``millionaire-service.xml`` via
   :func:`quantide.service.host_service.resolve_winsw_profile`; a missing,
   ambiguous or unsafe job is refused. It never falls back to a fixed
   ``commonappdata\\config``.

Every refusal happens before any tray quit, service stop, file copy or service
manager call. ``MIGRATION_REQUIRED`` is a controlled refusal (the Windows
in-place migration path is not wired yet), recording the real pre-migration
version. ``activate`` runs the strict version-aware health check after install.

Exit codes: ``0`` success/allowed, ``1`` refused/failed, ``2`` bad invocation.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from quantide.service.installer_apply_receipt import check_verdict

if TYPE_CHECKING:
    from quantide.migrations.registry import MigrationRegistry
    from quantide.service.migrate_apply import ApplyOutcome
    from quantide.service.windows_migration import MigrationPlan, RecoveryHooks
    from quantide.service.windows_preserve import PreservedRuntime

_PROBE = (
    "import json; from quantide.config.branding import get_runtime_version; "
    "print(json.dumps({'app_version': get_runtime_version()}))"
)

_RESOLUTION_PROBE = r"""
import json
from pathlib import Path
from quantide.migrations.profile import paired_profile_id
from quantide.migrations.startup import (
    DATABASE_FILE_NAME,
    StartupStorageError,
    inspect_startup_profile,
)

config = Path(__import__("os").environ["QUANTIDE_CONFIG_HOME"])
try:
    profile = inspect_startup_profile(config, db_path=config / DATABASE_FILE_NAME)
    data = profile.data_home
except StartupStorageError as error:
    state = str(getattr(error, "state", ""))
    detail = getattr(error, "detail", "")
    print(json.dumps({"ok": False, "state": state, "detail": detail}))
    raise SystemExit(0)
pid = None
if data is not None:
    pid = paired_profile_id(config / "config_manifest.json", data / "data_manifest.json")
print(json.dumps({
    "ok": True,
    "config_home": str(config),
    "data_home": str(data) if data is not None else None,
    "profile_id": pid,
}))
"""


class UpgradeRefused(RuntimeError):
    """The Windows upgrade cannot proceed safely; the old install is untouched."""

    def __init__(
        self,
        stage: str,
        code: str,
        detail: str,
        *,
        from_version: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.stage = stage
        self.code = code
        self.detail = detail
        self.from_version = from_version


@dataclass(frozen=True)
class UpgradeDecision:
    """Caller-facing result of the read-only pre-upgrade check."""

    allowed: bool
    stage: str
    verdict: str
    from_version: int | None
    detail: str
    candidate_version: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.allowed,
            "stage": self.stage,
            "verdict": self.verdict,
            "from_version": self.from_version,
            "detail": self.detail,
            "candidate_version": self.candidate_version,
        }


# A check runner receives the resolved config home and returns the real
# ``migrate.check`` payload plus its process exit code. The default shells out to
# the *candidate* runtime; tests inject the shared in-process payload builder with
# a test registry so a pending profile can be exercised without a successor release.
CheckRunner = Callable[[Path], tuple[dict[str, object], int]]
VersionProbe = Callable[[Path], str]


def _default_probe(python: Path) -> str:
    result = subprocess.run(
        [str(python), "-c", _PROBE],
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise UpgradeRefused(
            "candidate",
            "CANDIDATE_UNPROVEN",
            "the staged candidate runtime did not report its version",
        )
    payload = json.loads(result.stdout)
    version = payload.get("app_version")
    if not isinstance(version, str) or not version or version == "0.0.0":
        raise UpgradeRefused(
            "candidate",
            "CANDIDATE_UNPROVEN",
            "the staged candidate runtime reported no usable version",
        )
    return version


def _candidate_resolution(python: Path, config_home: Path, data_home: Path) -> dict[str, object]:
    """Ask the candidate how it actually resolves the config/data pair.

    The candidate runtime is the authority on which data home it will read for a
    given config home (saved ``app_home`` wins over a same-directory manifest,
    which wins over the environment). We run it with exactly the roots the WinSW
    job registers -- so a saved ``app_home`` or same-directory manifest that
    disagrees with the registered data root shows up as a resolution mismatch.
    """
    result = subprocess.run(
        [str(python), "-c", _RESOLUTION_PROBE],
        capture_output=True,
        check=False,
        timeout=120,
        env={
            **__import__("os").environ,
            "PYTHONUTF8": "1",
            "QUANTIDE_CONFIG_HOME": str(config_home),
            "QUANTIDE_DATA_HOME": str(data_home),
        },
    )
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise UpgradeRefused(
            "profile",
            "PROFILE_UNRESOLVED",
            "the candidate runtime could not report its resolved profile",
        ) from None
    if not isinstance(payload, dict):
        raise UpgradeRefused(
            "profile", "PROFILE_UNRESOLVED", "the candidate resolution was not an object"
        )
    return payload


def _candidate_check(
    python: Path, config_home: Path, data_home: Path
) -> tuple[dict[str, object], int]:
    result = subprocess.run(
        [
            str(python),
            "-m",
            "quantide.cli",
            "migrate",
            "check",
            "--json",
        ],
        capture_output=True,
        check=False,
        timeout=120,
        env={
            **__import__("os").environ,
            "PYTHONUTF8": "1",
            "QUANTIDE_CONFIG_HOME": str(config_home),
            "QUANTIDE_DATA_HOME": str(data_home),
        },
    )
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise UpgradeRefused(
            "check",
            "CHECK_UNREADABLE",
            "the candidate runtime did not emit a readable migrate check",
        ) from None
    if not isinstance(payload, dict):
        raise UpgradeRefused("check", "CHECK_UNREADABLE", "the migrate check was not an object")
    return payload, result.returncode


def _payload_version(payload: dict[str, object]) -> int | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    value = data.get("db_schema")
    return value if type(value) is int else None


def _same_root(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _resolve_pair(
    config_home: str | Path | None,
    service_xml: str | Path | None,
) -> tuple[Path, Path | None]:
    """Return the (config, data) roots the service registers, or refuse.

    When a WinSW job is present, both roots come from it and must pair to one
    ``profile_id`` via the existing manifest primitive. A config/data mismatch is
    a hard ``PROFILE_AMBIGUOUS`` refusal -- the old behaviour of dropping the
    data root and checking config alone is exactly the bypass this fixes.
    """
    from quantide.migrations.profile import paired_profile_id
    from quantide.service.host_service import WinswProfileError, resolve_winsw_profile

    if service_xml is None:
        if config_home is None:
            raise UpgradeRefused(
                "profile",
                "PROFILE_UNRESOLVED",
                "no existing WinSW configuration and no explicit profile were provided",
            )
        return Path(config_home), None
    try:
        config, data = resolve_winsw_profile(service_xml)
    except WinswProfileError as error:
        raise UpgradeRefused("profile", "PROFILE_AMBIGUOUS", str(error)) from None
    paired = paired_profile_id(config / "config_manifest.json", data / "data_manifest.json")
    if paired is None:
        raise UpgradeRefused(
            "profile",
            "PROFILE_AMBIGUOUS",
            "the WinSW config/data roots do not pair to one profile; refusing to "
            "check a config home against another profile's data",
        )
    return config, data


def _pair_profile_id(config: Path, data: Path) -> str | None:
    from quantide.migrations.profile import paired_profile_id

    return paired_profile_id(config / "config_manifest.json", data / "data_manifest.json")


def _write_handoff(
    path: Path,
    config: Path,
    data: Path,
    candidate_version: str | None,
    service_xml: str | Path,
    mode: str,
) -> None:
    """Record the verified pair and prepared XML identity for re-registration."""
    from quantide.service.winsw_handoff import (
        UpgradeHandoff,
        file_sha256,
        write_handoff,
    )

    try:
        digest = file_sha256(service_xml)
    except OSError:
        raise UpgradeRefused(
            "handoff",
            "HANDOFF_UNREADABLE",
            "the prepared WinSW configuration could not be read to bind the handoff",
        ) from None
    write_handoff(
        path,
        UpgradeHandoff(
            config_home=str(config),
            data_home=str(data),
            profile_id=_pair_profile_id(config, data),
            candidate_version=candidate_version,
            xml_path=str(Path(service_xml)),
            xml_sha256=digest,
            mode=mode,
        ),
    )


def _require_candidate_matches(resolution: dict[str, object], config: Path, data: Path) -> None:
    """Refuse unless the candidate resolved exactly the registered pair."""
    if resolution.get("ok") is not True:
        # The candidate could not resolve the registered config/data pair (for
        # example a stale saved app_home). That is a mismatch, not a pass.
        raise UpgradeRefused(
            "profile",
            "PROFILE_DATA_MISMATCH",
            "the candidate runtime could not resolve the registered profile pair",
        )
    resolved_config = resolution.get("config_home")
    resolved_data = resolution.get("data_home")
    if not isinstance(resolved_config, str) or not _same_root(Path(resolved_config), config):
        raise UpgradeRefused(
            "profile",
            "PROFILE_DATA_MISMATCH",
            "the candidate resolved a different config root than the service registers",
        )
    if not isinstance(resolved_data, str) or not _same_root(Path(resolved_data), data):
        raise UpgradeRefused(
            "profile",
            "PROFILE_DATA_MISMATCH",
            "the candidate resolved a different data root than the service registers; "
            "refusing to check another profile's data",
        )


def prepare_upgrade(
    config_home: str | Path | None = None,
    *,
    service_xml: str | Path | None = None,
    candidate_python: str | Path | None = None,
    check: CheckRunner | None = None,
    probe: VersionProbe | None = None,
    handoff_path: str | Path | None = None,
    mode: str = "upgrade",
) -> UpgradeDecision:
    """Judge the read-only check with the candidate runtime before any side effect.

    ``CURRENT`` for the candidate is the only state that may proceed. Anything
    that cannot prove a distinct candidate runtime, a genuinely paired profile,
    or a supported storage state is refused before the tray, service or files
    change.

    On success, if ``handoff_path`` is given, the verified pair, profile id,
    candidate version and the prepared XML identity are written there so the
    postinstall re-registration can require the *same* pair instead of
    re-deriving it from the (possibly swapped) current XML or environment.
    """
    # 1) Prove the candidate runtime before trusting any verdict it gives.
    candidate_version: str | None = None
    if candidate_python is not None:
        candidate_version = (probe or _default_probe)(Path(candidate_python))
    # 2) Resolve both roots the existing service registers and require they pair.
    config, data = _resolve_pair(config_home, service_xml)
    # 3) Prove the candidate resolves exactly the registered pair before trusting
    #    its migrate check. A config/data mismatch is refused here, not checked.
    if data is not None and check is None and candidate_python is not None:
        _require_candidate_matches(
            _candidate_resolution(Path(candidate_python), config, data), config, data
        )
    # 4) Run the check with the candidate runtime (or the injected test runner).
    if check is not None:
        payload, code = check(config)
    elif candidate_python is not None:
        payload, code = _candidate_check(
            Path(candidate_python), config, data if data is not None else config
        )
    else:
        # No candidate runtime and no injected runner: we cannot prove the
        # successor accepts this profile, so refuse instead of letting the old
        # runtime's CURRENT authorize an overwrite.
        raise UpgradeRefused(
            "candidate",
            "CANDIDATE_UNPROVEN",
            "no candidate runtime was provided; the existing runtime cannot prove "
            "the successor accepts this profile",
        )
    verdict = check_verdict(json.dumps(payload).encode("utf-8"), code)
    from_version = _payload_version(payload)
    if verdict == "current":
        if handoff_path is not None and service_xml is not None and data is not None:
            _write_handoff(Path(handoff_path), config, data, candidate_version, service_xml, mode)
        return UpgradeDecision(
            True,
            "check",
            verdict,
            from_version,
            "the candidate runtime reports the profile CURRENT; safe to install",
            candidate_version,
        )
    if verdict == "pending":
        return UpgradeDecision(
            False,
            "migrate",
            verdict,
            from_version,
            "the profile needs a migration that the Windows installer does not yet "
            "perform in place; the existing installation was left unchanged",
            candidate_version,
        )
    return UpgradeDecision(
        False,
        "check",
        verdict,
        from_version,
        "the upgrade check did not prove a supported storage state; the existing "
        "installation was left unchanged",
        candidate_version,
    )


# A health runner receives the resolved config home and returns the accepted
# health payload, or raises. The default uses the strict version-aware waiter.
HealthRunner = Callable[[Path], dict[str, object]]

# OS service hooks: stop/install/start act on the service; health checks it.
ServiceRootAction = Callable[[Path, Path], bool]
StopAction = Callable[[], bool]
ServiceHooks = tuple[
    Callable[[str], bool], ServiceRootAction, ServiceRootAction, Callable[[Path], bool]
]


def _default_health(config_home: Path, timeout: float = 45.0) -> dict[str, object]:
    from quantide.config.server_address import local_url
    from quantide.service.health_acceptance import (
        HealthExpectation,
        wait_for_health,
    )

    return wait_for_health(
        local_url(config_home) + "/api/health",
        HealthExpectation.from_current(),
        timeout=timeout,
    )


def activate_upgrade(
    config_home: str | Path | None = None,
    *,
    service_xml: str | Path | None = None,
    health: HealthRunner | None = None,
) -> dict[str, object]:
    """Require the strict version-aware health contract from the started service."""
    config, _data = _resolve_pair(config_home, service_xml)
    runner = health if health is not None else _default_health
    try:
        return runner(config)
    except UpgradeRefused:
        raise
    except Exception as error:  # noqa: BLE001 - any health failure is a refusal
        raise UpgradeRefused(
            "health",
            "HEALTH_FAILED",
            f"the started service did not pass the strict health check: {type(error).__name__}",
        ) from None


def _option(argv: list[str], name: str) -> str | None:
    for index, token in enumerate(argv):
        if token == name and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(name + "="):
            return token.split("=", 1)[1]
    return None


def _real_migration_hooks(config: Path, data: Path) -> ServiceHooks:
    """Build the OS service hooks the real ``migrate`` command uses.

    Recovery rebuilds the verified backup into a fresh directory under the
    service-owned base and re-registers it with the *installed* runtime. Native
    Windows cannot preserve a separate old runtime the way the POSIX archive
    keeps ``previous/``; recovery is therefore only claimed when the caller can
    prove the old runtime is still installed (see ``migrate`` in ``main``).
    """
    from quantide.service import host_service

    def stop(version: str) -> bool:
        return host_service.manage_service("stop") == 0

    def install(roots_config: Path, roots_data: Path) -> bool:
        return host_service.manage_service("install") == 0

    def start(roots_config: Path, roots_data: Path) -> bool:
        return host_service.manage_service("start") == 0

    def health(home: Path) -> bool:
        try:
            _default_health(home)
        except Exception:  # noqa: BLE001 - any health failure is a refusal
            return False
        return True

    return stop, install, start, health


def _real_stop_action() -> StopAction:
    """Return a real, verified service stop for the new service."""
    from quantide.service import host_service

    def stop() -> bool:
        return host_service.manage_service("stop") == 0

    return stop


def _real_service_action(action: str) -> Callable[[Path, Path], bool]:
    """Return a real service ``action`` (start/stop) for a recovered profile."""

    def run(_config: Path, _data: Path) -> bool:
        from quantide.service import host_service

        return host_service.manage_service(action) == 0

    return run


def _real_registration_supported(config: Path, data: Path) -> bool:
    """Whether the real service manager can persist the recovered roots."""
    from quantide.service import host_service

    return host_service.registration_supported(config, data)


def _real_preserve_action(install_root: Path) -> Callable[[], PreservedRuntime]:
    """Preserve the installed ``runtime`` before the upgrade overwrites it.

    The source is the currently installed runtime (``<install_root>/runtime``) and
    the target is a controlled ``<install_root>/previous-runtime``. A refusal here
    is a controlled migration refusal before any stop or overwrite.
    """
    from quantide.service.windows_preserve import preserve_runtime

    def preserve() -> PreservedRuntime:
        return preserve_runtime(install_root / "runtime", install_root / "previous-runtime")

    return preserve


def _command_modules(argv: list[str]) -> tuple[str, ...]:
    """Return the modules a ``python -m <module> ...`` command will import."""
    modules: list[str] = ["quantide"]
    for index, token in enumerate(argv[:-1]):
        if token == "-m":
            target = argv[index + 1]
            if target.startswith("quantide") and target not in modules:
                modules.append(target)
    return tuple(modules)


def _run_preserved(
    preserved: PreservedRuntime, argv: list[str], env_roots: tuple[Path, Path] | None = None
) -> bool:
    """Prove the preserved runtime, then run ``argv`` with it as ``sys.executable``.

    The preserved runtime is a real interpreter, so invoking it as a module runner
    makes its own ``sys.executable`` the preserved executor -- so a service
    install writes the preserved python into the WinSW job, and ``activate`` checks
    strict health from the preserved runtime's own version expectations.

    Before running anything, this re-proves *at command time* that the runtime
    still loads its own ``quantide`` (and the recovery modules) from inside the
    preserved tree, at the receipt's version. A caller's earlier preservation is
    not trusted: the application files can be removed or the runtime replaced
    afterwards, and an empty runtime would otherwise borrow a developer checkout
    (same version number) and still exit ``0``. A failed proof returns ``False``
    so no install/activate command runs. The command itself runs in the same
    isolated environment as the proof.
    """
    from quantide.service.windows_preserve import (
        PreserveRefused,
        run_runtime_command,
        verify_runtime_origin,
    )

    python = preserved.python
    if not python.is_file():
        return False
    expected = preserved.published_version or preserved.version
    required = _command_modules(argv)
    try:
        verify_runtime_origin(python, expected_version=expected, required_modules=required)
    except PreserveRefused:
        return False
    extra_env: dict[str, str] | None = None
    if env_roots is not None:
        extra_env = {
            "QUANTIDE_CONFIG_HOME": str(env_roots[0]),
            "QUANTIDE_DATA_HOME": str(env_roots[1]),
        }
    try:
        result = run_runtime_command(python, argv, extra_env=extra_env)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _install_old_preserved(config: Path, data: Path, preserved: PreservedRuntime) -> bool:
    """Install the recovered old service using the preserved executor."""
    return _run_preserved(preserved, ["-m", "quantide.cli", "service", "install"], (config, data))


def _health_old_preserved(config: Path, preserved: PreservedRuntime) -> bool:
    """Run strict version-aware health from the preserved (old) runtime."""
    return _run_preserved(
        preserved,
        ["-m", "quantide.service.windows_upgrade", "activate", "--config-home", str(config)],
    )


def _native_recovery_hooks(
    stop_new: StopAction | None,
    health_old: Callable[[Path], bool] | None,
    stop_old: StopAction | None,
) -> RecoveryHooks:
    """Build recovery hooks that use a preserved old runtime, or refuse.

    A failed new-version health must *always* stop the just-started new service;
    that stop is delegated to ``stop_new`` (the real service manager) and is never
    skipped. If a preserved old runtime is threaded in (``RecoveryHooks.
    preserved``), recovery rebuilds the verified backup and reinstalls/starts it
    with the preserved executor, gated by that executor's strict health. If no
    preserved runtime is available, ``_recover_old`` refuses before rebuilding,
    keeping the migrated database. The legacy ``health_old``/``stop_old`` hooks
    are accepted for tests but the preserved executor's strict health decides.
    """
    from quantide.service import windows_migration

    return windows_migration.RecoveryHooks(
        stop_new=stop_new or (lambda: False),
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=_real_registration_supported,
        install_old=lambda c, d: False,
        start_old=_real_service_action("start"),
        health_old=health_old or (lambda c: False),
        stop_old=stop_old or _real_stop_action(),
        install_old_preserved=_install_old_preserved,
        health_old_preserved=_health_old_preserved,
    )


def _run_plan(
    plan: MigrationPlan,
    hooks: ServiceHooks,
    recovery: RecoveryHooks,
    recovery_root: Path,
    apply: Callable[[MigrationPlan], ApplyOutcome] | None,
    preserve: Callable[[], PreservedRuntime] | None = None,
) -> dict[str, object]:
    """Run the orchestrator with concrete hooks and format the result."""
    from quantide.service import windows_migration

    stop, install, start, health = hooks
    result = windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: stop("old"),
        install_new=install,
        start_new=start,
        health_new=health,
        recovery=recovery,
        recovery_root=recovery_root,
        apply=apply,
        preserve=preserve,
    )
    # A CURRENT profile is a successful no-op; a refused/recovered outcome is not.
    noop = not result.recovered and not result.migrated
    return {
        "ok": result.recovered or result.migrated or noop,
        "recovered": result.recovered,
        "migrated": result.migrated,
        "noop": noop,
        "to_version": result.to_version,
    }


def _build_recovery(
    service_hooks: ServiceHooks,
    stop_new: StopAction | None,
    health_old: Callable[[Path], bool] | None,
    stop_old: StopAction | None,
) -> RecoveryHooks:
    """Resolve the new-service stop and build the recovery hooks."""
    resolved_stop_new = stop_new or (lambda: service_hooks[0]("new"))
    return _native_recovery_hooks(resolved_stop_new, health_old, stop_old)


def migrate_upgrade(
    config: Path,
    data: Path,
    *,
    backup_dir: Path,
    recovery_root: Path,
    registry: MigrationRegistry | None = None,
    hooks: ServiceHooks | None = None,
    health_old: Callable[[Path], bool] | None = None,
    apply: Callable[[MigrationPlan], ApplyOutcome] | None = None,
    stop_new: StopAction | None = None,
    stop_old: StopAction | None = None,
    preserve: Callable[[], PreservedRuntime] | None = None,
) -> dict[str, object]:
    """Run the Windows pending-migration orchestration with real OS hooks.

    The installed old runtime must be preserved *before* the old service is
    stopped or any file is overwritten; a preservation failure is a controlled
    refusal with nothing lost. When preservation succeeds, recovery reinstalls and
    restarts the recovered profile with the *preserved executor* and gates on that
    executor's strict health. Without a preserved runtime, recovery refuses after
    stopping the new service, keeping the migrated database. A failed new-version
    health always stops the new service first; the previous version is never
    falsely reported as recovered.
    """
    from quantide.migrations.baseline import PRODUCTION_REGISTRY
    from quantide.service import windows_migration

    plan = windows_migration.MigrationPlan(
        config_home=config,
        data_home=data,
        backup_dir=backup_dir,
        registry=registry or PRODUCTION_REGISTRY,
    )
    service_hooks = hooks or _real_migration_hooks(config, data)
    return _run_plan(
        plan,
        service_hooks,
        _build_recovery(service_hooks, stop_new, health_old, stop_old),
        recovery_root,
        apply,
        preserve=preserve,
    )


def _run_migrate(args: list[str], service_xml: str | None, config_home: str | None) -> int:
    """Drive a real pending migration with OS hooks, or refuse honestly."""
    from quantide.service.windows_migration import MigrationRefused

    backup_dir = _option(args, "--backup-dir")
    recovery_root = _option(args, "--recovery-root")
    if not backup_dir or not recovery_root:
        print(json.dumps({"ok": False, "stage": "args", "code": "MISSING_PATHS"}))
        return 2
    try:
        config, data = _resolve_pair(config_home, service_xml)
    except UpgradeRefused as error:
        print(json.dumps({"ok": False, "stage": error.stage, "code": error.code}))
        return 1
    if data is None:
        print(json.dumps({"ok": False, "stage": "profile", "code": "PROFILE_UNRESOLVED"}))
        return 1
    from quantide.service import host_service

    try:
        preserve = _real_preserve_action(host_service.install_root())
    except Exception:  # noqa: BLE001 - an unresolvable install root is a refusal
        print(json.dumps({"ok": False, "stage": "preserve", "code": "PRESERVE_UNRESOLVED"}))
        return 1
    try:
        result = migrate_upgrade(
            config,
            data,
            backup_dir=Path(backup_dir),
            recovery_root=Path(recovery_root),
            stop_new=_real_stop_action(),
            preserve=preserve,
        )
    except MigrationRefused as error:
        payload: dict[str, object] = {"ok": False, "stage": error.stage}
        if error.service_stopped is not None:
            payload["service_stopped"] = error.service_stopped
        if error.partial:
            payload.update(
                {
                    "partial": True,
                    "from_version": error.from_version,
                    "stored_version": error.stored_version,
                    "applied": list(error.applied),
                    "failure_stage": error.failure_stage,
                }
            )
        print(json.dumps(payload))
        return 1
    print(json.dumps(result))
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in {"prepare", "activate", "migrate"}:
        print(
            "usage: python -m quantide.service.windows_upgrade "
            "prepare|activate|migrate [--service-xml PATH] [--candidate-python PATH] "
            "[--handoff PATH]",
            file=sys.stderr,
        )
        return 2
    command = args[0]
    service_xml = _option(args, "--service-xml")
    config_home = _option(args, "--config-home")
    if command == "prepare":
        candidate_python = _option(args, "--candidate-python")
        handoff_path = _option(args, "--handoff")
        try:
            decision = prepare_upgrade(
                config_home,
                service_xml=service_xml,
                candidate_python=candidate_python,
                handoff_path=handoff_path,
            )
        except UpgradeRefused as error:
            print(json.dumps({"ok": False, "stage": error.stage, "code": error.code}))
            return 1
        print(json.dumps(decision.as_dict()))
        return 0 if decision.allowed else 1
    if command == "migrate":
        return _run_migrate(args, service_xml, config_home)
    if not config_home and not service_xml:
        print(json.dumps({"ok": False, "code": "MISSING_CONFIG_HOME"}))
        return 2
    timeout_text = _option(args, "--timeout")
    timeout = float(timeout_text) if timeout_text else 45.0
    try:
        payload = activate_upgrade(
            config_home,
            service_xml=service_xml,
            health=lambda home: _default_health(home, timeout),
        )
    except UpgradeRefused as error:
        print(json.dumps({"ok": False, "stage": error.stage, "code": error.code}))
        return 1
    print(json.dumps({"ok": True, "stage": "health", "pid": payload.get("pid")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
