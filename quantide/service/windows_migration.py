"""Windows pending-migration orchestration: backup, apply, health, recovery.

The Windows installer preflight refuses ``MIGRATION_REQUIRED`` today. This module
is the next stage: it reuses the *same* primitives the POSIX installer already
uses, composed into one orchestrator that runs while the old WinSW service is
stopped:

1. stop the old service (confirm it stopped before touching data);
2. write an independently verified cold backup of the live v1 profile;
3. apply the pending migrations with the verified backup under the profile stop
   locks and the canonical migration lock;
4. install and start the new service, then require the strict version-aware
   health contract;
5. if the new version's health fails, stop it, rebuild the verified
   pre-migration backup into a controlled target, prove the recovered profile is
   ``CURRENT`` at the real pre-migration version with the original rows, register
   that pair, and only report recovered once the *old* version's health passes.

The migrated database is kept as evidence and never overwritten. Every failure
is a :class:`MigrationRefused` with a stage; a failed apply starts no service and
leaves the v1 database untouched.

Only existing, independently verified primitives are used:
:func:`quantide.migrations.backup_bundle.create_profile_bundle` /
``verify_profile_bundle``, :func:`quantide.service.migrate_apply.
apply_pending_migrations`, and :func:`quantide.service.installer_recovery.
recover_profile`. The OS service manager and health waiter are injected, so tests
drive a fake manager against a real temporary SQLite profile; native Windows
service-account ACLs, file locks and registry lifecycle remain a separate gap.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from quantide.migrations.baseline import PRODUCTION_REGISTRY
from quantide.migrations.registry import MigrationRegistry
from quantide.migrations.startup import DATABASE_FILE_NAME

if TYPE_CHECKING:
    from quantide.migrations.runner import MigrationPlan as RunnerPlan
    from quantide.service.installer_recovery import RecoveredProfile
    from quantide.service.migrate_apply import ApplyOutcome
    from quantide.service.windows_preserve import PreservedRuntime


class MigrationRefused(RuntimeError):
    """The orchestrated migration stopped safely at ``stage``.

    Structured facts from a real apply refusal are preserved so a partial commit
    (an earlier step committed, a later step rolled back) is distinguishable from
    a clean rollback. ``service_stopped`` records whether the just-started service
    was actually stopped before a recovery was attempted.
    """

    def __init__(
        self,
        stage: str,
        detail: str,
        *,
        service_stopped: bool | None = None,
        partial: bool = False,
        from_version: int | None = None,
        stored_version: int | None = None,
        applied: tuple[str, ...] = (),
        backup_verified: bool = False,
        failure_stage: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.stage = stage
        self.detail = detail
        self.service_stopped = service_stopped
        self.partial = partial
        self.from_version = from_version
        self.stored_version = stored_version
        self.applied = applied
        self.backup_verified = backup_verified
        self.failure_stage = failure_stage


@dataclass(frozen=True)
class MigrationPlan:
    """Everything one pending migration needs, with no live-service lookup."""

    config_home: Path
    data_home: Path
    backup_dir: Path
    registry: MigrationRegistry = PRODUCTION_REGISTRY
    candidate_version: str | None = None


@dataclass(frozen=True)
class RecoveryHooks:
    """The old-version recovery actions, injected so tests use a fake manager.

    ``stop_old`` stops the old service before recovery installs the rebuilt
    profile over it; it is separate from ``stop_new`` so a failed new version is
    always stopped regardless of whether an old runtime exists. It defaults to a
    stop that is *not* confirmed (returns ``False``): a caller that never supplies
    a real stop interface must never be reported as having stopped the service.

    When a runtime preserved by :func:`quantide.service.windows_preserve.
    preserve_runtime` is available it is threaded through ``preserved`` and the
    runtime-aware ``install_old_preserved``/``health_old_preserved`` hooks are
    used, so the recovered old service genuinely runs the preserved executor and
    its strict health decides. If a preserved runtime is present but these hooks
    are missing, recovery is refused rather than run against the wrong executor.
    """

    stop_new: Callable[[], bool]
    recover: Callable[[Path, Path, int], RecoveredProfile]
    registration_supported: Callable[[Path, Path], bool]
    install_old: Callable[[Path, Path], bool]
    start_old: Callable[[Path, Path], bool]
    health_old: Callable[[Path], bool]
    stop_old: Callable[[], bool] = lambda: False
    preserved: PreservedRuntime | None = None
    install_old_preserved: Callable[[Path, Path, PreservedRuntime], bool] | None = None
    health_old_preserved: Callable[[Path, PreservedRuntime], bool] | None = None


@dataclass(frozen=True)
class MigrationResult:
    """Outcome of one orchestrated migration (success or recovered old)."""

    recovered: bool
    migrated: bool
    to_version: int
    recovered_profile: RecoveredProfile | None = None


def _default_apply(plan: MigrationPlan) -> ApplyOutcome:
    from quantide.service.migrate_apply import apply_pending_migrations

    return apply_pending_migrations(
        config_home=plan.config_home,
        data_home=plan.data_home,
        database=plan.config_home / DATABASE_FILE_NAME,
        backup_dir=plan.backup_dir,
        registry=plan.registry,
        app_version=plan.candidate_version,
    )


def recover_profile(
    backup_dir: str | Path, recovery_root: str | Path, expected_from: int
) -> RecoveredProfile:
    """Rebuild the verified backup into ``recovery_root`` or refuse."""
    from quantide.service.installer_recovery import RecoveryError
    from quantide.service.installer_recovery import recover_profile as _recover

    try:
        return _recover(backup_dir, recovery_root, expected_from)
    except RecoveryError as error:
        raise MigrationRefused(
            "recovery", f"rebuild of the verified backup failed at {error.stage}"
        ) from None


def _cold_backup(plan: MigrationPlan) -> None:
    """Write and independently verify one cold backup of the stopped profile."""
    from quantide.migrations.backup_bundle import (
        create_profile_bundle,
        verify_profile_bundle,
    )

    try:
        create_profile_bundle(plan.config_home, plan.data_home, plan.backup_dir)
        verify_profile_bundle(plan.backup_dir)
    except Exception as error:  # noqa: BLE001 - any backup failure is a refusal
        raise MigrationRefused(
            "backup", f"cold backup was not verified: {type(error).__name__}"
        ) from None


def _apply(
    plan: MigrationPlan, apply: Callable[[MigrationPlan], ApplyOutcome] | None
) -> ApplyOutcome:
    from quantide.service.migrate_apply import ApplyRefused

    try:
        return (apply or _default_apply)(plan)
    except MigrationRefused:
        raise
    except ApplyRefused as error:
        # Preserve the real structured facts so a partial commit is never
        # flattened into a generic failure. ``applied`` is non-empty only when an
        # earlier step committed, so it distinguishes a partial commit from a
        # clean rollback/refusal. No service is started either way.
        partial = bool(error.applied)
        if partial:
            detail = (
                f"apply committed {len(error.applied)} step(s) then failed at "
                f"{error.stage or 'unknown'}; the database is at v{error.stored_version} "
                f"(not v{error.from_version}), no service was started"
            )
        else:
            detail = (
                f"apply was refused before any step committed ({error.code}); "
                f"the database remains at v{error.stored_version}, no service was started"
            )
        raise MigrationRefused(
            "apply",
            detail,
            partial=partial,
            from_version=error.from_version,
            stored_version=error.stored_version,
            applied=tuple(error.applied),
            backup_verified=error.backup_verified,
            failure_stage=error.stage,
        ) from None
    except Exception as error:  # noqa: BLE001 - any apply failure is a refusal
        raise MigrationRefused("apply", f"apply failed: {type(error).__name__}") from None


def _install_and_start(
    plan: MigrationPlan,
    install_new: Callable[[Path, Path], bool],
    start_new: Callable[[Path, Path], bool],
) -> None:
    if not install_new(plan.config_home, plan.data_home):
        raise MigrationRefused("install", "the new service could not be installed")
    if not start_new(plan.config_home, plan.data_home):
        raise MigrationRefused("start", "the new service could not be started")


def _healthy(health: Callable[[Path], bool], config_home: Path) -> bool:
    """Return the strict health result; any probe error/timeout is unhealthy."""
    try:
        return health(config_home)
    except Exception:  # noqa: BLE001 - a raising/timeout probe is a failed health
        return False


def _stop_started_new(hooks: RecoveryHooks) -> None:
    """Stop the just-started new service and verify it, or refuse.

    A failed health means the new service must not keep running against the
    migrated database. This runs even when no old runtime is preserved; if the
    stop cannot be confirmed, recovery is blocked and the refusal says so.
    """
    if not hooks.stop_new():
        raise MigrationRefused(
            "recovery-stop",
            "the new service could not be stopped after a failed health check; it "
            "may still be running against the migrated database and recovery was "
            "not attempted",
            service_stopped=False,
        )


def _recover_old(
    plan: MigrationPlan,
    hooks: RecoveryHooks,
    recovery_root: Path,
    *,
    expected_from: int,
    to_version: int,
) -> MigrationResult:
    if hooks.preserved is None:
        # No preserved old runtime: rebuilding would only be started with the
        # wrong executor. Refuse honestly, keeping the migrated database.
        raise MigrationRefused(
            "recovery",
            "the previous runtime was not preserved, so it cannot be restarted; "
            "the migrated database was kept and no old service was started",
            service_stopped=True,
        )
    recovered = _rebuild_recovered_profile(plan, hooks, recovery_root, expected_from)
    if not hooks.registration_supported(recovered.config_home, recovered.data_home):
        raise MigrationRefused(
            "registration",
            "the service manager cannot persist the recovered profile; no old service was started",
            service_stopped=True,
        )
    if not _install_recovered_old(hooks, recovered):
        raise MigrationRefused(
            "recovery-install",
            "the preserved old service could not be installed",
            service_stopped=True,
        )
    if not hooks.start_old(recovered.config_home, recovered.data_home):
        raise MigrationRefused(
            "recovery-start",
            "the old service could not be started",
            service_stopped=True,
        )
    if not _healthy_old(hooks, recovered.config_home):
        # The recovered old service is unhealthy (a raising/timeout probe counts
        # as unhealthy): stop it so nothing runs against the rebuilt profile, and
        # report that the recovery did not succeed.
        stopped = hooks.stop_old()
        raise MigrationRefused(
            "recovery-health",
            "the recovered old service did not pass strict health; it was "
            + ("stopped and" if stopped else "left running and")
            + " not reported as recovered",
            service_stopped=stopped,
        )
    return MigrationResult(
        recovered=True, migrated=False, to_version=to_version, recovered_profile=recovered
    )


def _rebuild_recovered_profile(
    plan: MigrationPlan,
    hooks: RecoveryHooks,
    recovery_root: Path,
    expected_from: int,
) -> RecoveredProfile:
    recovery_root.mkdir(parents=True, exist_ok=True)
    target = recovery_root / (plan.candidate_version or "recovered")
    return hooks.recover(plan.backup_dir, target, expected_from)


def _install_recovered_old(hooks: RecoveryHooks, recovered: RecoveredProfile) -> bool:
    """Install the recovered profile, using the preserved executor when present.

    A preserved runtime is installed through its own hook so the recovered old
    service actually runs the preserved executor. If a preserved runtime exists
    but no preserved-install hook was supplied, this is refused (returns False)
    rather than installing with the wrong runtime.
    """
    if hooks.preserved is not None:
        if hooks.install_old_preserved is None:
            return False
        return hooks.install_old_preserved(
            recovered.config_home, recovered.data_home, hooks.preserved
        )
    return hooks.install_old(recovered.config_home, recovered.data_home)


def _healthy_old(hooks: RecoveryHooks, config_home: Path) -> bool:
    """Strict old-version health, using the preserved executor when present."""
    if hooks.preserved is not None:
        if hooks.health_old_preserved is None:
            return False
        try:
            return hooks.health_old_preserved(config_home, hooks.preserved)
        except Exception:  # noqa: BLE001 - a raising/timeout probe is unhealthy
            return False
    return _healthy(hooks.health_old, config_home)


def _pending_plan(plan: MigrationPlan) -> RunnerPlan:
    """Return the migration plan, refusing if the profile cannot be read."""
    from quantide.migrations.runner import MigrationError, plan_migrations

    try:
        return plan_migrations(plan.config_home / DATABASE_FILE_NAME, registry=plan.registry)
    except MigrationError as error:
        raise MigrationRefused(
            "check", f"the profile could not be inspected: {error.detail}"
        ) from None


def run_pending_migration(
    plan: MigrationPlan,
    *,
    stop_old: Callable[[], bool],
    install_new: Callable[[Path, Path], bool],
    start_new: Callable[[Path, Path], bool],
    health_new: Callable[[Path], bool],
    recovery: RecoveryHooks,
    recovery_root: str | Path,
    apply: Callable[[MigrationPlan], ApplyOutcome] | None = None,
    preserve: Callable[[], PreservedRuntime] | None = None,
) -> MigrationResult:
    """Stop, back up, apply, start new, health-check, and recover on failure.

    When ``preserve`` is supplied it runs *before* the old service is stopped and
    before any file is overwritten, so an upgrade whose old runtime cannot be
    preserved is refused with nothing lost. Its ``PreserveRefused`` (or any
    exception) becomes a controlled ``preserve`` refusal.
    """
    current = _pending_plan(plan)
    if not current.pending:
        # Nothing to migrate: never stop a running service for a no-op.
        return MigrationResult(recovered=False, migrated=False, to_version=current.current_version)
    preserved = None
    if preserve is not None:
        try:
            preserved = preserve()
        except MigrationRefused:
            raise
        except Exception as error:  # noqa: BLE001 - any preservation failure is a refusal
            raise MigrationRefused(
                "preserve",
                "the installed old runtime could not be preserved; the upgrade was "
                f"refused before any change ({type(error).__name__})",
            ) from None
    if not stop_old():
        raise MigrationRefused("stop", "the old service did not stop cleanly")
    _cold_backup(plan)
    outcome = _apply(plan, apply)
    _install_and_start(plan, install_new, start_new)
    if _healthy(health_new, plan.config_home):
        return MigrationResult(recovered=False, migrated=True, to_version=outcome.to_version)
    # The new version started but is unhealthy. Stop it *first*, even when no old
    # runtime is preserved; a service running against a half-verified install is
    # never left up, and an unconfirmed stop blocks recovery.
    _stop_started_new(recovery)
    return _recover_old(
        plan,
        _attach_preserved(recovery, preserved),
        Path(recovery_root),
        expected_from=outcome.from_version,
        to_version=outcome.to_version,
    )


def _attach_preserved(recovery: RecoveryHooks, preserved: PreservedRuntime | None) -> RecoveryHooks:
    """Bind a preserved runtime to the recovery hooks, if one was produced."""
    if preserved is None:
        return recovery
    return replace(recovery, preserved=preserved)


__all__ = [
    "MigrationPlan",
    "MigrationRefused",
    "MigrationResult",
    "RecoveryHooks",
    "recover_profile",
    "run_pending_migration",
]
