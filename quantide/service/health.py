"""Version-aware readiness snapshot for the public ``/api/health`` endpoint.

The snapshot is captured once at application startup from the already accepted
strict startup profile decision. Health requests only read this immutable
in-memory snapshot: they never reopen SQLite, probe migration locks, create
sidecars, run migrations or re-verify the profile.

``readiness`` means the web process and the storage contract are ready: the
profile was verified ``CURRENT`` after any fresh initialization, the stored
DB/config/data versions match this program, and the runtime bootstrap did not
fail. It does not mean the first-run wizard or market data is complete;
``business_ready`` reports that separate fact.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from quantide.data.schema_guard import StorageInspection, StorageState
from quantide.migrations.baseline import PRODUCTION_REGISTRY
from quantide.migrations.registry import MigrationRegistry
from quantide.storage_versions import (
    CONFIG_VERSION,
    DATA_LAYOUT_VERSION,
    DB_SCHEMA_VERSION,
    VersionInfo,
    get_version_info,
)

_UNKNOWN = "UNKNOWN"
_CURRENT = "CURRENT"


@dataclass(frozen=True)
class HealthSnapshot:
    """Immutable health facts captured at startup; safe to serve on every request."""

    version: dict[str, Any]
    migration_state: str
    pending: tuple[dict[str, Any], ...]
    storage_ready: bool
    version_ready: bool
    runtime_ok: bool
    business_ready: bool

    @property
    def readiness(self) -> bool:
        """Whether the web process and storage contract are safe to serve."""
        return self.storage_ready and self.version_ready and self.runtime_ok

    def payload(self, *, pid: int, edition: str) -> dict[str, Any]:
        """Return the stable JSON payload without paths, secrets or profile ids."""
        data_sync_ready, data_sync_blockers = _data_sync_status()
        if not self.runtime_ok:
            status = "degraded"
        elif not self.readiness:
            status = "blocked"
        else:
            status = "ok"
        return {
            "status": status,
            "pid": pid,
            "edition": edition,
            "readiness": self.readiness,
            "business_ready": self.business_ready,
            "data_sync_ready": data_sync_ready,
            "data_sync_blockers": data_sync_blockers,
            "version": dict(self.version),
            "migration": {
                "state": self.migration_state,
                "pending": list(self.pending),
            },
        }

    @property
    def http_status(self) -> int:
        """Healthy only when the runtime is up and the storage contract is ready."""
        return 200 if self.runtime_ok and self.readiness else 503


def _pending_migrations(
    current_version: int | None,
    registry: MigrationRegistry,
) -> tuple[dict[str, Any], ...]:
    if current_version is None:
        return ()
    return tuple(
        {
            "version": migration.version,
            "name": migration.name,
            "checksum": migration.checksum,
        }
        for migration in registry.migrations
        if migration.version > current_version
    )


def _data_sync_status() -> tuple[bool, list[dict[str, str]]]:
    """Expose unresolved daily-data gaps without leaking provider error text."""
    try:
        from quantide.service.data_gaps import DataGapStore

        blockers = [
            {
                "dataset": record.dataset,
                "start": record.start.isoformat(),
                "end": record.end.isoformat(),
                "asset": record.asset,
                "reason_code": record.reason_code,
            }
            for record in DataGapStore().active()
            if record.dataset == "daily_bars"
        ]
    except Exception:
        return False, [{"dataset": "daily_bars", "reason_code": "status_unavailable"}]
    return not blockers, blockers[:20]


def _storage_versions(
    inspection: StorageInspection | None,
    *,
    verified: bool,
) -> tuple[int | None, int | None, int | None]:
    if inspection is None or not verified:
        return None, None, None
    return (
        inspection.database.migration_version,
        inspection.config.version,
        inspection.data.version,
    )


def _storage_compatibility_state(
    inspection: StorageInspection,
    *,
    verified: bool,
    pending: tuple[dict[str, Any], ...],
    versions: tuple[int | None, int | None, int | None],
) -> str:
    """Classify one inspection against this program's storage versions."""
    if inspection.state is not StorageState.CURRENT:
        if inspection.state is StorageState.MIGRATION_REQUIRED:
            return StorageState.MIGRATION_REQUIRED.value if pending else _UNKNOWN
        return inspection.state.value
    if not verified:
        return _UNKNOWN
    current_version, config_version, data_version = versions
    if current_version is None or config_version is None or data_version is None:
        return _UNKNOWN
    if current_version > DB_SCHEMA_VERSION:
        return StorageState.DATABASE_NEWER.value
    if config_version > CONFIG_VERSION:
        return StorageState.CONFIG_NEWER.value
    if data_version > DATA_LAYOUT_VERSION:
        return StorageState.DATA_LAYOUT_NEWER.value
    if pending:
        return StorageState.MIGRATION_REQUIRED.value
    if versions == (DB_SCHEMA_VERSION, CONFIG_VERSION, DATA_LAYOUT_VERSION):
        return _CURRENT
    return _UNKNOWN


def _compatibility_state(
    inspection: StorageInspection | None,
    *,
    verified: bool,
    pending: tuple[dict[str, Any], ...],
    current_version: int | None,
    config_version: int | None,
    data_version: int | None,
) -> str:
    """Report ``CURRENT`` only for a verified, exactly matching profile.

    Newer stored versions get their explicit compatibility state, a lower
    database version is ``MIGRATION_REQUIRED`` only when the registry really
    contains a migration for it, and every other anomaly stays ``UNKNOWN``.
    """
    if inspection is None:
        return _UNKNOWN
    return _storage_compatibility_state(
        inspection,
        verified=verified,
        pending=pending,
        versions=(current_version, config_version, data_version),
    )


def build_health_snapshot(
    inspection: StorageInspection | None,
    *,
    startup_failed: bool,
    business_ready: bool,
    registry: MigrationRegistry = PRODUCTION_REGISTRY,
    versions: VersionInfo | None = None,
) -> HealthSnapshot:
    """Build the startup snapshot from the verified profile inspection.

    ``inspection=None`` or an inspection that is not a checksum-verified
    ``CURRENT`` profile is reported as unverified/``UNKNOWN``; it is never
    silently upgraded to ``CURRENT``.
    """
    facts = versions if versions is not None else get_version_info()
    verified = bool(
        inspection is not None
        and inspection.state is StorageState.CURRENT
        and inspection.checksums_verified
    )
    current_version, config_version, data_version = _storage_versions(inspection, verified=verified)
    history_verified = bool(inspection is not None and inspection.checksums_verified)
    known_db_version = inspection.database.migration_version if inspection is not None else None
    pending = _pending_migrations(known_db_version, registry) if history_verified else ()
    migration_state = _compatibility_state(
        inspection,
        verified=verified,
        pending=pending,
        current_version=current_version,
        config_version=config_version,
        data_version=data_version,
    )
    version_ready = bool(
        verified
        and not pending
        and current_version == DB_SCHEMA_VERSION
        and config_version == CONFIG_VERSION
        and data_version == DATA_LAYOUT_VERSION
    )
    return HealthSnapshot(
        version={
            "app": facts.app_version,
            "db_schema": current_version,
            "config": config_version,
            "data_layout": data_version,
            "plugin_api": facts.plugin_api_version,
            "model_format": facts.model_format_version,
            "cli_schema": facts.cli_schema_version,
            "skill": facts.skill_version,
        },
        migration_state=migration_state,
        pending=pending,
        storage_ready=verified,
        version_ready=version_ready,
        runtime_ok=not startup_failed,
        business_ready=bool(business_ready),
    )


__all__ = ["HealthSnapshot", "build_health_snapshot"]
