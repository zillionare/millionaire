r"""Windows pending-migration orchestration: backup, apply, health, recovery.

The earlier Windows slices only *refused* ``MIGRATION_REQUIRED``. This suite
drives the next step: reuse the same verified-backup / apply / strict-health /
recovery primitives the POSIX installer uses, but through one Windows
orchestrator that runs with the **candidate** runtime while the old service is
stopped.

The reviewer's priority is the *failure* path, so these cases pin:

* a real frozen v1 SQLite profile is backed up (independently verified), then
  migrated to v2 by the real in-process runner;
* when the new version's strict health fails, the orchestrator stops the new
  service, rebuilds the verified pre-migration backup into a controlled target,
  registers that pair, and only reports recovered when the old version's health
  passes -- the migrated database is preserved as evidence, never overwritten;
* a failed apply that did not commit must not start any service and must leave
  the v1 database untouched (old version preserved);
* a partial commit, an unconfirmed rollback, or a platform that cannot register
  the recovered pair is a controlled refusal, not a false "recovered".

A fake service manager / health waiter stands in for the OS; only temporary
SQLite and fake runtime wrappers are used. No real install, service, registry or
user data is touched. Native Windows ACL / file-lock / registry evidence remains
a separate gap (see ``NATIVE_GAPS``).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations import PRODUCTION_REGISTRY, Migration, compute_checksum
from quantide.service import windows_migration

REPO = Path(__file__).resolve().parents[4]
FIXTURE = REPO / "tests" / "assets" / "upgrade" / "v06_v1_baseline"

NATIVE_GAPS = (
    "real python.exe runtime under the WinSW service account",
    "service account read/write + ACL on the service-owned base",
    "Windows file locks and the migration/instance lock semantics",
    "real registry/Services lifecycle (install/stop/start/uninstall)",
)


# --- real v1 -> v2 test registry ------------------------------------------


def _test_registry():
    def apply_v2(connection, context):
        connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
        connection.execute(
            "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
        )

    return PRODUCTION_REGISTRY.with_migration(
        Migration(
            2,
            "v2_normalize_review_ledger",
            compute_checksum("windows-orchestration-v2"),
            apply_v2,
            lambda connection, context: None,
        )
    )


def _profile(tmp_path: Path) -> Path:
    profile = tmp_path / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    return profile


def _orders(database: Path) -> list[tuple]:
    with (
        closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection,
        connection,
    ):
        return connection.execute(
            "SELECT qtoid, asset, side, shares, tm, price FROM orders ORDER BY qtoid"
        ).fetchall()


def _user_version(database: Path) -> int:
    with (
        closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection,
        connection,
    ):
        return int(connection.execute("pragma user_version").fetchone()[0])


# --- fake service manager + health ----------------------------------------


class FakeService:
    """A fake WinSW/OS manager that records calls and can fail on demand."""

    def __init__(
        self,
        *,
        new_health: bool = True,
        old_health: bool = True,
        stop_fails: bool = False,
        health_raises: BaseException | None = None,
    ) -> None:
        self.new_health = new_health
        self.old_health = old_health
        self.stop_fails = stop_fails
        self.health_raises = health_raises
        self.calls: list[str] = []
        self.running: str | None = None

    def stop(self, version: str) -> bool:
        self.calls.append(f"stop:{version}")
        if self.stop_fails and version == "new":
            # The stop request was issued but could not be confirmed: the service
            # is still running.
            return False
        self.running = None
        return True

    def install(self, version: str, config: Path, data: Path) -> bool:
        self.calls.append(f"install:{version}")
        return True

    def start(self, version: str, config: Path, data: Path) -> bool:
        self.calls.append(f"start:{version}")
        self.running = version
        return True

    def health(self, version: str, config: Path) -> bool:
        self.calls.append(f"health:{version}")
        if version == "new" and self.health_raises is not None:
            raise self.health_raises
        return self.new_health if version == "new" else self.old_health

    def registration_supported(self, config: Path, data: Path) -> bool:
        self.calls.append("registration_supported")
        return True


def _fake_preserved(tmp_path: Path):
    """Stand in for a preserved runtime the recovery hooks can carry."""
    from quantide.service.windows_preserve import PreservedRuntime

    python = tmp_path / "previous-runtime" / "python.exe"
    return PreservedRuntime(
        root=python.parent,
        python=python,
        version="0.6.0",
        source_python=tmp_path / "app" / "runtime" / "python.exe",
        source_version="0.6.0",
    )


def _recovery_for(service: FakeService, preserved=None) -> windows_migration.RecoveryHooks:
    return windows_migration.RecoveryHooks(
        stop_new=lambda: service.stop("new"),
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=lambda config, data: service.registration_supported(config, data),
        install_old=lambda config, data: service.install("old", config, data),
        start_old=lambda config, data: service.start("old", config, data),
        health_old=lambda config: service.health("old", config),
        stop_old=lambda: service.stop("old"),
        preserved=preserved,
        install_old_preserved=(lambda config, data, p: service.install("old", config, data)),
        health_old_preserved=lambda config, p: service.health("old", config),
    )


def _native_recovery_for(service: FakeService) -> windows_migration.RecoveryHooks:
    """Mimic native Windows with no preserved runtime: refuse recovery."""
    return windows_migration.RecoveryHooks(
        stop_new=lambda: service.stop("new"),
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=lambda c, d: False,
        install_old=lambda c, d: False,
        start_old=lambda c, d: False,
        health_old=lambda c: False,
        stop_old=lambda: service.stop("old"),
    )


def _run(
    plan: windows_migration.MigrationPlan,
    service: FakeService,
    *,
    apply=None,
    native: bool = False,
    preserved=None,
) -> windows_migration.MigrationResult:
    recovery = (
        _native_recovery_for(service)
        if native
        else _recovery_for(service, preserved or _fake_preserved(plan.backup_dir.parent))
    )
    return windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: service.stop("old"),
        install_new=lambda config, data: service.install("new", config, data),
        start_new=lambda config, data: service.start("new", config, data),
        health_new=lambda config: service.health("new", config),
        recovery=recovery,
        recovery_root=plan.backup_dir.parent / "recovery",
        apply=apply,
    )


def _plan(tmp_path: Path) -> windows_migration.MigrationPlan:
    profile = _profile(tmp_path)
    return windows_migration.MigrationPlan(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "backup",
        registry=_test_registry(),
        candidate_version="0.7.0",
    )


# --- success path ---------------------------------------------------------


def test_successful_migration_switches_to_new_and_passes_health(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    service = FakeService()

    result = windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: service.stop("old"),
        install_new=lambda config, data: service.install("new", config, data),
        start_new=lambda config, data: service.start("new", config, data),
        health_new=lambda config: service.health("new", config),
        recovery=windows_migration.RecoveryHooks(
            stop_new=lambda: service.stop("new"),
            recover=lambda backup, root, expected: windows_migration.recover_profile(
                backup, root, expected
            ),
            registration_supported=lambda config, data: service.registration_supported(
                config, data
            ),
            install_old=lambda config, data: service.install("old", config, data),
            start_old=lambda config, data: service.start("old", config, data),
            health_old=lambda config: service.health("old", config),
        ),
        recovery_root=tmp_path / "recovery",
    )

    assert result.recovered is False and result.migrated is True
    assert result.to_version == 2
    assert _user_version(plan.config_home / "quantide.db") == 2
    assert service.calls == [
        "stop:old",
        "install:new",
        "start:new",
        "health:new",
    ]


# --- the failure path the reviewer prioritised ----------------------------


def test_new_health_failure_recovers_old_from_verified_backup(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    source_orders = _orders(plan.config_home / "quantide.db")
    service = FakeService(new_health=False, old_health=True)
    recovery_root = tmp_path / "recovery"

    result = windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: service.stop("old"),
        install_new=lambda config, data: service.install("new", config, data),
        start_new=lambda config, data: service.start("new", config, data),
        health_new=lambda config: service.health("new", config),
        recovery=_recovery_for(service, _fake_preserved(tmp_path)),
        recovery_root=recovery_root,
    )

    assert result.recovered is True and result.migrated is False
    # The new service was stopped before touching data.
    assert "stop:new" in service.calls
    # The migrated live database is preserved as evidence (still v2).
    assert _user_version(plan.config_home / "quantide.db") == 2
    # The recovered profile is v1 with the original rows.
    recovered = sorted(p for p in recovery_root.rglob("quantide.db") if p.is_file())
    assert recovered, f"no recovered profile under {recovery_root}"
    assert _user_version(recovered[0]) == 1
    assert _orders(recovered[0]) == source_orders
    # The old version was started and health-checked before recovery is claimed.
    assert service.calls[-2:] == ["start:old", "health:old"]


def test_recovery_health_failure_is_not_reported_as_recovered(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    service = FakeService(new_health=False, old_health=False)

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: service.stop("old"),
            install_new=lambda config, data: service.install("new", config, data),
            start_new=lambda config, data: service.start("new", config, data),
            health_new=lambda config: service.health("new", config),
            recovery=_recovery_for(service, _fake_preserved(tmp_path)),
            recovery_root=tmp_path / "recovery",
        )
    assert caught.value.stage == "recovery-health"
    assert "recovered" not in caught.value.detail.lower() or "not" in caught.value.detail.lower()


def test_preserved_executor_is_handed_to_recovery_and_its_health_decides(
    tmp_path: Path,
) -> None:
    """Recovery must install via the preserved executor and gate on its health.

    The generic ``health_old`` returns True, but the *preserved* executor's strict
    health returns False. Recovery must use the preserved executor's verdict and
    refuse -- proving the preserved executor (not the generic hook) decides.
    """
    plan = _plan(tmp_path)
    service = FakeService(new_health=False, old_health=True)
    preserved = _fake_preserved(tmp_path)
    seen: list[str] = []

    hooks = windows_migration.RecoveryHooks(
        stop_new=lambda: service.stop("new"),
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=lambda c, d: True,
        install_old=lambda c, d: service.install("old", c, d),
        start_old=lambda c, d: service.start("old", c, d),
        health_old=lambda c: True,  # generic health would pass
        stop_old=lambda: service.stop("old"),
        preserved=preserved,
        install_old_preserved=lambda c, d, p: (
            seen.append(f"install-preserved:{p.version}") or service.install("old", c, d)
        ),
        health_old_preserved=lambda c, p: seen.append("health-preserved") or False,
    )

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: service.stop("old"),
            install_new=lambda config, data: service.install("new", config, data),
            start_new=lambda config, data: service.start("new", config, data),
            health_new=lambda config: service.health("new", config),
            recovery=hooks,
            recovery_root=tmp_path / "recovery",
        )

    # The preserved executor installed the old service and its strict health was
    # the deciding probe (the generic one was never used).
    assert "install-preserved:0.6.0" in seen
    assert "health-preserved" in seen
    assert caught.value.stage == "recovery-health"


def test_preserved_executor_health_success_recovers(tmp_path: Path) -> None:
    """When the preserved executor's strict health passes, recovery is reported."""
    plan = _plan(tmp_path)
    service = FakeService(new_health=False)
    preserved = _fake_preserved(tmp_path)
    used: list[str] = []

    hooks = windows_migration.RecoveryHooks(
        stop_new=lambda: service.stop("new"),
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=lambda c, d: True,
        install_old=lambda c, d: False,  # must not be used when preserved exists
        start_old=lambda c, d: service.start("old", c, d),
        health_old=lambda c: False,  # must not be used when preserved exists
        stop_old=lambda: service.stop("old"),
        preserved=preserved,
        install_old_preserved=lambda c, d, p: (
            used.append("install") or service.install("old", c, d)
        ),
        health_old_preserved=lambda c, p: used.append("health") or True,
    )

    result = windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: service.stop("old"),
        install_new=lambda config, data: service.install("new", config, data),
        start_new=lambda config, data: service.start("new", config, data),
        health_new=lambda config: service.health("new", config),
        recovery=hooks,
        recovery_root=tmp_path / "recovery",
    )
    assert result.recovered is True
    assert used == ["install", "health"]


def test_unregistrable_recovery_is_refused_before_switch(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    service = FakeService(new_health=False, old_health=True)
    preserved = _fake_preserved(tmp_path)

    def hooks() -> windows_migration.RecoveryHooks:
        return windows_migration.RecoveryHooks(
            stop_new=lambda: service.stop("new"),
            recover=lambda backup, root, expected: windows_migration.recover_profile(
                backup, root, expected
            ),
            registration_supported=lambda config, data: False,
            install_old=lambda config, data: service.install("old", config, data),
            start_old=lambda config, data: service.start("old", config, data),
            health_old=lambda config: service.health("old", config),
            preserved=preserved,
            install_old_preserved=lambda c, d, p: service.install("old", c, d),
            health_old_preserved=lambda c, p: service.health("old", c),
        )

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: service.stop("old"),
            install_new=lambda config, data: service.install("new", config, data),
            start_new=lambda config, data: service.start("new", config, data),
            health_new=lambda config: service.health("new", config),
            recovery=hooks(),
            recovery_root=tmp_path / "recovery",
        )
    assert caught.value.stage == "registration"
    # The old service was never started against the recovered profile.
    assert "start:old" not in service.calls
    assert "install:old" not in service.calls


def test_failed_apply_does_not_start_any_service(tmp_path: Path) -> None:
    """A refused apply leaves the v1 database untouched and starts nothing."""
    profile = _profile(tmp_path)
    before = (profile / "quantide.db").read_bytes()

    plan = windows_migration.MigrationPlan(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "backup",
        registry=_test_registry(),
        candidate_version="0.7.0",
    )
    service = FakeService()

    def refused_apply(_plan):
        from quantide.service.migrate_apply import ApplyRefused

        raise ApplyRefused(
            "BUNDLE_NOT_FOUND",
            "backup bundle is not a verified pre-migration backup",
            exit_code=2,
            from_version=1,
            stored_version=1,
        )

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: service.stop("old"),
            install_new=lambda config, data: service.install("new", config, data),
            start_new=lambda config, data: service.start("new", config, data),
            health_new=lambda config: service.health("new", config),
            recovery=windows_migration.RecoveryHooks(
                stop_new=lambda: service.stop("new"),
                recover=lambda backup, root, expected: windows_migration.recover_profile(
                    backup, root, expected
                ),
                registration_supported=lambda config, data: service.registration_supported(
                    config, data
                ),
                install_old=lambda config, data: service.install("old", config, data),
                start_old=lambda config, data: service.start("old", config, data),
                health_old=lambda config: service.health("old", config),
            ),
            recovery_root=tmp_path / "recovery",
            apply=refused_apply,
        )
    assert caught.value.stage == "apply"
    # Nothing was installed/started, and the v1 database is byte-identical.
    assert "install:new" not in service.calls
    assert "start:new" not in service.calls
    assert "start:old" not in service.calls
    assert (profile / "quantide.db").read_bytes() == before


def test_native_windows_evidence_is_still_missing() -> None:
    assert NATIVE_GAPS


# --- old-runtime preservation gate (positive / negative chain) ------------


def test_preservation_runs_before_stop_and_allows_the_migration(tmp_path: Path) -> None:
    """Positive chain: a proven preservation precedes the stop; migration succeeds."""
    plan = _plan(tmp_path)
    service = FakeService()
    events: list[str] = []

    def preserve() -> object:
        events.append("preserve")
        return object()

    result = windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: events.append("stop") or service.stop("old"),
        install_new=lambda config, data: service.install("new", config, data),
        start_new=lambda config, data: service.start("new", config, data),
        health_new=lambda config: service.health("new", config),
        recovery=_recovery_for(service),
        recovery_root=tmp_path / "recovery",
        preserve=preserve,
    )

    assert result.migrated is True
    # Preservation happens before the old service is stopped.
    assert events[0] == "preserve" and "stop" in events
    assert events.index("preserve") < events.index("stop")


def test_preservation_failure_refuses_before_any_change(tmp_path: Path) -> None:
    """Negative chain: unprovable old runtime -> controlled refusal, nothing touched."""
    from quantide.service.windows_preserve import PreserveRefused

    plan = _plan(tmp_path)
    service = FakeService()
    version_before = _user_version(plan.config_home / "quantide.db")

    def preserve() -> object:
        raise PreserveRefused("probe", "the preserved runtime could not prove it runs")

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_migration.run_pending_migration(
            plan,
            stop_old=lambda: service.stop("old"),
            install_new=lambda config, data: service.install("new", config, data),
            start_new=lambda config, data: service.start("new", config, data),
            health_new=lambda config: service.health("new", config),
            recovery=_recovery_for(service),
            recovery_root=tmp_path / "recovery",
            preserve=preserve,
        )

    assert caught.value.stage == "preserve"
    # No service was stopped/installed/started and the database is unchanged.
    assert service.calls == []
    assert _user_version(plan.config_home / "quantide.db") == version_before
    assert not (tmp_path / "backup").exists()


def test_preservation_skipped_for_current_profile(tmp_path: Path) -> None:
    """A CURRENT profile must not preserve anything (no pending migration)."""
    from quantide.migrations.baseline import PRODUCTION_REGISTRY

    profile = _profile(tmp_path)
    plan = windows_migration.MigrationPlan(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "backup",
        registry=PRODUCTION_REGISTRY,
    )
    called: list[str] = []

    def preserve() -> object:
        called.append("preserve")
        return object()

    result = windows_migration.run_pending_migration(
        plan,
        stop_old=lambda: True,
        install_new=lambda c, d: True,
        start_new=lambda c, d: True,
        health_new=lambda c: True,
        recovery=_recovery_for(FakeService()),
        recovery_root=tmp_path / "recovery",
        preserve=preserve,
    )
    assert result.migrated is False
    assert called == []


# --- reviewer counterexample 1: health failure must stop the new service ---


def test_health_false_stops_the_started_new_service(tmp_path: Path) -> None:
    """A health ``False`` must issue a stop and verify it, even with no old runtime.

    The reviewer's defect: with ``health_new=False`` the call sequence ended at
    ``health:new`` and the new service was still running, yet the refusal claimed
    "no service was started". A failed health must always stop the started new
    service and report whether that stop was confirmed.
    """
    plan = _plan(tmp_path)
    service = FakeService(new_health=False)

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        _run(plan, service, native=True)

    # The stop request was issued and the service is no longer running.
    assert "stop:new" in service.calls
    assert service.running is None
    assert caught.value.stage == "recovery"
    assert caught.value.service_stopped is True


def test_health_exception_stops_the_started_new_service(tmp_path: Path) -> None:
    """A health probe that raises (timeout/exception) also stops the new service."""
    plan = _plan(tmp_path)
    service = FakeService(health_raises=TimeoutError("probe timed out"))

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        _run(plan, service, native=True)

    assert "stop:new" in service.calls
    assert service.running is None
    assert caught.value.service_stopped is True


def test_unconfirmed_new_stop_is_reported_and_blocks_recovery(tmp_path: Path) -> None:
    """If the new service cannot be stopped, refuse accurately and do not recover."""
    plan = _plan(tmp_path)
    service = FakeService(new_health=False, stop_fails=True)

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        _run(plan, service, native=True)

    assert caught.value.stage == "recovery-stop"
    assert caught.value.service_stopped is False
    # The new service is still running and no old service was started.
    assert service.running == "new"
    assert "start:old" not in service.calls
    assert "install:old" not in service.calls


def test_recovered_old_health_failure_stops_the_old_service(tmp_path: Path) -> None:
    """A recovered old service that fails health must itself be stopped."""
    plan = _plan(tmp_path)
    service = FakeService(new_health=False, old_health=False)

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        _run(plan, service)

    assert caught.value.stage == "recovery-health"
    # The old service was started, health-checked, then stopped.
    assert "start:old" in service.calls
    assert "stop:old" in service.calls[-2:] or service.calls[-1] == "stop:old"
    assert service.running is None


def test_old_health_raising_is_treated_as_unhealthy_and_stops_old(tmp_path: Path) -> None:
    """An old health probe that raises/timeouts must be caught, not escape.

    The reviewer's defect: ``if not hooks.health_old(...)`` propagated a raising
    probe (timeout/exception) as an uncaught error, so no stop was attempted and
    no accurate ``service_stopped`` was reported. A raising probe must be treated
    exactly like a ``False`` result: stop the started old service and report it.
    """
    plan = _plan(tmp_path)
    calls: list[str] = []
    preserved = _fake_preserved(tmp_path)

    def raising_health(_home: Path, _preserved: object) -> bool:
        calls.append("health:old")
        raise TimeoutError("old health probe timed out")

    def stop_old() -> bool:
        calls.append("stop:old")
        return True

    hooks = windows_migration.RecoveryHooks(
        stop_new=lambda: True,
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=lambda c, d: True,
        install_old=lambda c, d: True,
        start_old=lambda c, d: True,
        health_old=lambda c: False,
        stop_old=stop_old,
        preserved=preserved,
        install_old_preserved=lambda c, d, p: True,
        health_old_preserved=raising_health,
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

    refused = caught.value
    assert refused.stage == "recovery-health"
    assert refused.service_stopped is True
    # The old service was started, its (raising) health was probed, then stopped.
    assert "health:old" in calls and calls[-1] == "stop:old"


def test_missing_stop_old_does_not_claim_the_service_was_stopped(tmp_path: Path) -> None:
    """With no real stop interface, the refusal must not claim it was stopped.

    The reviewer's defect: ``RecoveryHooks.stop_old`` defaulted to ``lambda:
    True``, so a caller that never supplied a real stop interface still produced
    ``service_stopped=True``. Only a real injected stop that confirms success may
    be reported as stopped; otherwise it is ``False`` (still running).
    """
    plan = _plan(tmp_path)
    hooks = windows_migration.RecoveryHooks(
        stop_new=lambda: True,
        recover=lambda backup, root, expected: windows_migration.recover_profile(
            backup, root, expected
        ),
        registration_supported=lambda c, d: True,
        install_old=lambda c, d: True,
        start_old=lambda c, d: True,
        health_old=lambda c: False,
        # No stop_old supplied: there is no confirmed way to stop the old service.
        preserved=_fake_preserved(tmp_path),
        install_old_preserved=lambda c, d, p: True,
        health_old_preserved=lambda c, p: False,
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

    refused = caught.value
    assert refused.stage == "recovery-health"
    # No confirmed stop interface -> never claim the service was stopped.
    assert refused.service_stopped is False


# --- reviewer counterexample 2: partial commit keeps structured facts -----


def _partial_registry():
    def apply_v2(connection, context):
        connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")

    def apply_v3(connection, context):
        connection.execute("ALTER TABLE review_ledger ADD COLUMN extra INTEGER")

    def verify_v3(connection, context):
        raise RuntimeError("v3 verify fails")

    return PRODUCTION_REGISTRY.with_migration(
        Migration(2, "v2_normalize", compute_checksum("partial-v2"), apply_v2, lambda c, x: None)
    ).with_migration(Migration(3, "v3_broken", compute_checksum("partial-v3"), apply_v3, verify_v3))


def test_partial_commit_preserves_structured_facts_and_starts_no_service(
    tmp_path: Path,
) -> None:
    """v2 commits, v3 verify fails: keep real version/applied/stage, not just FAILED.

    The reviewer's defect: a real ``ApplyRefused`` was flattened to
    ``apply was refused: MIGRATION_FAILED``, losing ``from_version``,
    ``stored_version``, the applied steps, the backup fact and the failure stage.
    A partial commit must be distinguishable from a clean rollback and must never
    be reported as "the v1 database was untouched".
    """
    profile = _profile(tmp_path)
    plan = windows_migration.MigrationPlan(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "backup",
        registry=_partial_registry(),
        candidate_version="0.7.0",
    )
    service = FakeService()

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        _run(plan, service)

    refused = caught.value
    assert refused.stage == "apply"
    assert refused.partial is True
    assert refused.from_version == 1
    assert refused.stored_version == 2
    assert refused.applied == ("v2_normalize",)
    assert refused.backup_verified is True
    # The failure stage is the real one, not a collapsed placeholder.
    assert refused.failure_stage == "verify"
    # Disk really is at v2 and no service was installed or started.
    assert _user_version(profile / "quantide.db") == 2
    assert "install:new" not in service.calls
    assert "start:new" not in service.calls
    assert "start:old" not in service.calls
    # The message must not claim the v1 database is untouched; it states the
    # real partial state (v2, not v1).
    assert "untouched" not in refused.detail.lower()
    assert "at v2" in refused.detail.lower()


def test_partial_commit_via_entrypoint_does_not_report_success(tmp_path: Path) -> None:
    """The real entry point must not return ok after a partial commit."""
    from quantide.service import windows_upgrade

    profile = _profile(tmp_path)
    service = FakeService()

    def hooks(config: Path, data: Path):
        return (
            lambda _version: service.stop("old"),
            lambda c, d: service.install("new", c, d),
            lambda c, d: service.start("new", c, d),
            lambda home: service.health("new", home),
        )

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_upgrade.migrate_upgrade(
            profile,
            profile,
            backup_dir=tmp_path / "backup",
            recovery_root=tmp_path / "recovery",
            registry=_partial_registry(),
            hooks=hooks(profile, profile),
        )
    assert caught.value.partial is True
    assert _user_version(profile / "quantide.db") == 2
    assert "start:new" not in service.calls


def test_migrate_cli_current_profile_is_a_noop(tmp_path: Path) -> None:
    """The real ``migrate`` CLI entry point resolves the pair and no-ops."""
    import os
    import subprocess
    import sys

    base = tmp_path / "service base"
    base.mkdir()
    profile = base / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    xml = base / "millionaire-service.xml"
    xml.write_text(
        "<?xml version='1.0' encoding='utf-8'?><service><id>millionaire</id>"
        f'<env name="QUANTIDE_CONFIG_HOME" value="{profile}" />'
        f'<env name="QUANTIDE_DATA_HOME" value="{profile}" />'
        "</service>",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MILLIONAIRE_SERVICE_HOME": str(base),
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.service.windows_upgrade",
            "migrate",
            "--service-xml",
            str(xml),
            "--backup-dir",
            str(tmp_path / "backup"),
            "--recovery-root",
            str(tmp_path / "recovery"),
        ],
        env={**env, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    # A CURRENT profile is a clean no-op: nothing stopped, no backup required.
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["noop"] is True
    assert payload["migrated"] is False and payload["recovered"] is False
    assert not (tmp_path / "backup").exists()


def test_migrate_cli_serializes_partial_facts_and_nonzero_exit(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """``_run_migrate`` must serialize real partial facts and exit nonzero."""
    from quantide.service import windows_upgrade

    base = tmp_path / "service base"
    base.mkdir()
    profile = base / "profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    xml = base / "millionaire-service.xml"
    xml.write_text(
        "<?xml version='1.0' encoding='utf-8'?><service><id>millionaire</id>"
        f'<env name="QUANTIDE_CONFIG_HOME" value="{profile}" />'
        f'<env name="QUANTIDE_DATA_HOME" value="{profile}" />'
        "</service>",
        encoding="utf-8",
    )
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))

    def partial(*_args: object, **_kwargs: object):
        raise windows_migration.MigrationRefused(
            "apply",
            "apply committed 1 step(s) then failed at verify; the database is at "
            "v2 (not v1), no service was started",
            partial=True,
            from_version=1,
            stored_version=2,
            applied=("v2_normalize",),
            backup_verified=True,
            failure_stage="verify",
        )

    monkeypatch.setattr(windows_upgrade, "migrate_upgrade", partial)
    code = windows_upgrade.main(
        [
            "migrate",
            "--service-xml",
            str(xml),
            "--backup-dir",
            str(tmp_path / "backup"),
            "--recovery-root",
            str(tmp_path / "recovery"),
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and payload["stage"] == "apply"
    assert payload["partial"] is True
    assert payload["from_version"] == 1 and payload["stored_version"] == 2
    assert payload["applied"] == ["v2_normalize"]
    assert payload["failure_stage"] == "verify"


def test_current_profile_is_a_noop_and_never_touches_the_service(tmp_path: Path) -> None:
    """A CURRENT profile must not stop/install/start anything."""
    from quantide.migrations.baseline import PRODUCTION_REGISTRY

    profile = _profile(tmp_path)
    plan = windows_migration.MigrationPlan(
        config_home=profile,
        data_home=profile,
        backup_dir=tmp_path / "backup",
        registry=PRODUCTION_REGISTRY,
    )
    calls: list[str] = []

    def never(*_args: object, **_kwargs: object) -> bool:
        calls.append("side-effect")
        return True

    result = windows_migration.run_pending_migration(
        plan,
        stop_old=never,
        install_new=never,
        start_new=never,
        health_new=never,
        recovery=windows_migration.RecoveryHooks(
            stop_new=never,
            recover=never,
            registration_supported=never,
            install_old=never,
            start_old=never,
            health_old=never,
        ),
        recovery_root=tmp_path / "recovery",
    )
    assert result.migrated is False and result.recovered is False
    assert result.to_version == 1
    assert calls == []


# --- real migrate_upgrade entry point (injected hooks) --------------------


def test_migrate_upgrade_entrypoint_refuses_recovery_without_old_runtime(
    tmp_path: Path,
) -> None:
    """The real entry point never claims recovery when the old runtime is gone.

    Native Windows does not preserve a previous runtime, so a new-version health
    failure must be a controlled refusal: the migrated database is kept and no
    service is started, never a false "recovered".
    """
    from quantide.service import windows_upgrade

    profile = _profile(tmp_path)
    calls: list[str] = []

    def hooks(config: Path, data: Path):
        def stop(_version: str) -> bool:
            calls.append("stop")
            return True

        def install(c: Path, d: Path) -> bool:
            calls.append("install")
            return True

        def start(c: Path, d: Path) -> bool:
            calls.append("start")
            return True

        def health(home: Path) -> bool:
            calls.append("health")
            return False

        return stop, install, start, health

    with pytest.raises(windows_migration.MigrationRefused) as caught:
        windows_upgrade.migrate_upgrade(
            profile,
            profile,
            backup_dir=tmp_path / "backup",
            recovery_root=tmp_path / "recovery",
            registry=_test_registry(),
            hooks=hooks(profile, profile),
        )
    # The new service was stopped, then recovery was refused (no old runtime).
    assert caught.value.stage == "recovery"
    assert caught.value.service_stopped is True
    assert calls.count("health") == 1
    # stop is called for the old service, and again to stop the new one.
    assert calls.count("stop") == 2
    assert _user_version(profile / "quantide.db") == 2
