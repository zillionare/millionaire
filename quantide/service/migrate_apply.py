"""One real ``migrate apply`` write: verified backup, stop locks, transaction.

This is the write half of ``migrate apply``. It is deliberately small and
composes only primitives already verified elsewhere:

- :func:`quantide.migrations.backup_eligibility.verify_migration_backup` proves
  the caller-supplied bundle belongs to *this* live profile, is at the plan's
  current version and matches the current business state. A bundle version, a
  ``profile_core`` directory, a path or a boolean flag never authorizes a
  write on their own.
- :func:`quantide.migrations.activity.exclusive_profile` holds the profile stop
  locks (service instance + initialization) so no service can start mid-write.
- :func:`quantide.migrations.runner.apply_migrations` holds the canonical
  ``quantide.migrate.lock`` and applies each migration in one transaction,
  rolling back on a failed verify.

The backup is re-checked under the migration lock through ``pre_write`` so the
bytes cannot change between the first check and the first write. Any refusal
happens before the first transaction, leaving the source database untouched.
The production CLI always passes :data:`PRODUCTION_REGISTRY` (v1 only); tests
pass a test-side registry through the service function, never the CLI.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from quantide.data.schema_guard import StorageState
from quantide.migrations.activity import (
    MIGRATION_LOCK_NAME,
    ProfileActivityError,
    exclusive_profile,
)
from quantide.migrations.backup_eligibility import (
    BackupEligibilityError,
    MigrationBackupEligibility,
    verify_migration_backup,
)
from quantide.migrations.baseline import PRODUCTION_REGISTRY
from quantide.migrations.registry import MigrationRegistry
from quantide.migrations.runner import (
    MigrationError,
    MigrationPlan,
    MigrationResult,
    RunnerState,
    apply_migrations,
    plan_migrations,
)


class ApplyRefused(RuntimeError):
    """The write was refused, with the real partial state it left behind.

    ``applied``/``stored_version``/``rolled_back``/``stage`` describe what the
    database actually contains after a failure. Because each migration commits
    in its own transaction, an earlier step can be committed while a later step
    rolls back; callers must report that partial state, never "nothing changed".
    """

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        exit_code: int,
        applied: tuple[str, ...] = (),
        from_version: int | None = None,
        stored_version: int | None = None,
        backup_verified: bool = False,
        lock_acquired: bool = False,
        rolled_back: bool | None = None,
        stage: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.exit_code = exit_code
        self.applied = applied
        self.from_version = from_version
        self.stored_version = stored_version
        self.backup_verified = backup_verified
        self.lock_acquired = lock_acquired
        self.rolled_back = rolled_back
        self.stage = stage

    @property
    def source_modified(self) -> bool:
        return bool(self.applied)


@dataclass(frozen=True)
class ApplyOutcome:
    """Facts of one successful or no-op application."""

    from_version: int
    to_version: int
    applied: tuple[str, ...]
    backup: MigrationBackupEligibility | None
    duration_ms: int
    source_modified: bool


def _eligible(
    backup_dir: Path,
    config_home: Path,
    data_home: Path,
    database: Path,
    expected_from: int,
) -> MigrationBackupEligibility:
    try:
        return verify_migration_backup(
            backup_dir,
            config_home=config_home,
            data_home=data_home,
            db_path=database,
            expected_from=expected_from,
        )
    except BackupEligibilityError as error:
        code = error.code
        exit_code = 2 if code == "BUNDLE_NOT_FOUND" else 4
        raise ApplyRefused(
            code,
            error.detail,
            exit_code=exit_code,
            from_version=expected_from,
            stored_version=expected_from,
        ) from None


def _migration_error(error: MigrationError, from_version: int, backup_ok: bool) -> ApplyRefused:
    if error.state in {RunnerState.LOCKED, StorageState.LOCKED}:
        return ApplyRefused(
            "LOCKED",
            error.detail,
            exit_code=5,
            from_version=from_version,
            stored_version=error.stored_version or from_version,
            backup_verified=backup_ok,
            lock_acquired=True,
            rolled_back=error.rolled_back,
            stage=error.stage,
        )
    if error.state is RunnerState.FAILED:
        return ApplyRefused(
            "MIGRATION_FAILED",
            error.detail,
            exit_code=5,
            applied=error.applied,
            from_version=from_version,
            stored_version=error.stored_version or from_version,
            backup_verified=backup_ok,
            lock_acquired=True,
            rolled_back=error.rolled_back,
            stage=error.stage,
        )
    return ApplyRefused(
        getattr(error.state, "value", "MIGRATION_FAILED"),
        error.detail,
        exit_code=4,
        applied=error.applied,
        from_version=from_version,
        stored_version=error.stored_version or from_version,
        backup_verified=backup_ok,
        lock_acquired=True,
        rolled_back=error.rolled_back,
        stage=error.stage,
    )


def _pre_write_check(
    backup_dir: Path,
    config: Path,
    data: Path,
    db_path: Path,
    first_version: int,
) -> Callable[[MigrationPlan], None]:
    """Re-prove the backup under the migration lock, before the first write."""

    def pre_write(locked_plan: MigrationPlan) -> None:
        if locked_plan.current_version != first_version:
            raise MigrationError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "迁移锁内重读的版本与首次计划不一致，拒绝写入",
                stage="precheck",
            )
        _eligible(backup_dir, config, data, db_path, locked_plan.current_version)

    return pre_write


def _run_apply(
    config: Path,
    data: Path,
    db_path: Path,
    registry: MigrationRegistry,
    app_version: str | None,
    pre_write: Callable[[MigrationPlan], None],
    from_version: int,
    backup_ok: bool,
) -> MigrationResult:
    """Hold the stop locks, then run the lock-guarded transaction applier."""
    try:
        with exclusive_profile(config, data):
            return apply_migrations(
                db_path,
                registry=registry,
                lock_path=config / MIGRATION_LOCK_NAME,
                app_version=app_version,
                pre_write=pre_write,
            )
    except ProfileActivityError as error:
        exit_code = 5 if error.state is StorageState.LOCKED else 4
        code = "LOCKED" if exit_code == 5 else "ACTIVITY_UNKNOWN"
        raise ApplyRefused(
            code,
            error.detail,
            exit_code=exit_code,
            from_version=from_version,
            stored_version=from_version,
            backup_verified=backup_ok,
        ) from None
    except MigrationError as error:
        raise _migration_error(error, from_version, backup_ok) from None


def apply_pending_migrations(
    *,
    config_home: str | Path,
    data_home: str | Path,
    database: str | Path,
    backup_dir: str | Path,
    registry: MigrationRegistry = PRODUCTION_REGISTRY,
    app_version: str | None = None,
) -> ApplyOutcome:
    """Apply the pending plan for one stopped profile with a verified backup."""
    config = Path(config_home)
    data = Path(data_home)
    db_path = Path(database)
    plan: MigrationPlan = plan_migrations(db_path, registry=registry)
    if not plan.pending:
        return ApplyOutcome(
            plan.current_version,
            plan.current_version,
            (),
            None,
            0,
            False,
        )

    # First eligibility check before touching the profile at all.
    backup = _eligible(Path(backup_dir), config, data, db_path, plan.current_version)
    pre_write = _pre_write_check(Path(backup_dir), config, data, db_path, plan.current_version)
    result = _run_apply(
        config,
        data,
        db_path,
        registry,
        app_version,
        pre_write,
        plan.current_version,
        backup_ok=True,
    )
    return ApplyOutcome(
        result.from_version,
        result.to_version,
        result.applied,
        backup,
        result.duration_ms,
        bool(result.applied),
    )


__all__ = [
    "ApplyOutcome",
    "ApplyRefused",
    "apply_pending_migrations",
]
