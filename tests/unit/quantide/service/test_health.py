"""Readiness snapshot used by the public ``/api/health`` endpoint."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from quantide.data.schema_guard import (
    ManifestInspection,
    SchemaInspection,
    StorageInspection,
    StorageState,
)
from quantide.migrations import PRODUCTION_REGISTRY
from quantide.migrations.registry import Migration, MigrationRegistry, compute_checksum
from quantide.service.health import build_health_snapshot
from quantide.storage_versions import get_version_info

DATABASE_FILE_NAME = "quantide.db"


def _current_inspection(
    *,
    checksums_verified: bool = True,
    db_version: int = 1,
    config_version: int = 1,
    data_version: int = 1,
) -> StorageInspection:
    return StorageInspection(
        state=StorageState.CURRENT,
        database=SchemaInspection(
            state=StorageState.CURRENT,
            user_version=db_version,
            migration_version=db_version,
            latest_migration=None,
            detail="",
            checksums_verified=checksums_verified,
        ),
        config=ManifestInspection(StorageState.CURRENT, config_version, ""),
        data=ManifestInspection(StorageState.CURRENT, data_version, ""),
        detail="",
    )


def _test_v2_registry() -> MigrationRegistry:
    def noop(connection: sqlite3.Connection, context: object) -> None:
        del connection, context

    return PRODUCTION_REGISTRY.with_migration(
        Migration(
            version=2,
            name="test_only_health_marker",
            checksum=compute_checksum("health-test-v2"),
            apply=noop,
            verify=noop,
        )
    )


def _payload(snapshot):
    return snapshot.payload(pid=1234, edition="millionaire")


def test_verified_current_profile_is_ready_with_real_versions():
    versions = get_version_info()

    snapshot = build_health_snapshot(
        _current_inspection(),
        startup_failed=False,
        business_ready=True,
    )
    payload = _payload(snapshot)

    assert snapshot.readiness is True
    assert snapshot.http_status == 200
    assert payload["status"] == "ok"
    assert payload["readiness"] is True
    assert payload["business_ready"] is True
    assert payload["pid"] == 1234
    assert payload["edition"] == "millionaire"
    assert payload["version"] == {
        "app": versions.app_version,
        "db_schema": 1,
        "config": 1,
        "data_layout": 1,
        "plugin_api": versions.plugin_api_version,
        "model_format": versions.model_format_version,
        "cli_schema": versions.cli_schema_version,
        "skill": versions.skill_version,
    }
    assert payload["migration"] == {"state": "CURRENT", "pending": []}


def test_fresh_wizard_is_web_ready_but_not_business_ready():
    snapshot = build_health_snapshot(
        _current_inspection(),
        startup_failed=False,
        business_ready=False,
    )
    payload = _payload(snapshot)

    assert payload["status"] == "ok"
    assert payload["readiness"] is True
    assert payload["business_ready"] is False


def test_missing_inspection_never_claims_current_or_ready():
    snapshot = build_health_snapshot(
        None,
        startup_failed=False,
        business_ready=False,
    )
    payload = _payload(snapshot)

    assert snapshot.readiness is False
    assert payload["migration"] == {"state": "UNKNOWN", "pending": []}
    assert payload["version"]["db_schema"] is None
    assert payload["version"]["config"] is None
    assert payload["version"]["data_layout"] is None


def test_unverified_checksums_are_not_current():
    snapshot = build_health_snapshot(
        _current_inspection(checksums_verified=False),
        startup_failed=False,
        business_ready=True,
    )

    assert snapshot.readiness is False
    assert snapshot.migration_state == "UNKNOWN"
    assert snapshot.version["db_schema"] is None


def test_newer_manifest_versions_never_claim_current():
    config_newer = build_health_snapshot(
        _current_inspection(config_version=2),
        startup_failed=False,
        business_ready=True,
    )
    data_newer = build_health_snapshot(
        _current_inspection(data_version=2),
        startup_failed=False,
        business_ready=True,
    )
    database_newer = build_health_snapshot(
        _current_inspection(db_version=2),
        startup_failed=False,
        business_ready=True,
    )

    for snapshot, expected_state in (
        (config_newer, "CONFIG_NEWER"),
        (data_newer, "DATA_LAYOUT_NEWER"),
        (database_newer, "DATABASE_NEWER"),
    ):
        payload = _payload(snapshot)
        assert snapshot.readiness is False
        assert snapshot.http_status == 503
        assert payload["status"] == "blocked"
        assert payload["migration"]["state"] == expected_state


def test_lower_versions_need_a_real_registered_migration():
    no_registry_step = build_health_snapshot(
        _current_inspection(db_version=0),
        startup_failed=False,
        business_ready=True,
        registry=MigrationRegistry(()),
    )
    assert no_registry_step.readiness is False
    assert no_registry_step.migration_state == "UNKNOWN"
    assert no_registry_step.pending == ()

    registered_step = build_health_snapshot(
        _current_inspection(db_version=1),
        startup_failed=False,
        business_ready=True,
        registry=_test_v2_registry(),
    )
    assert registered_step.migration_state == "MIGRATION_REQUIRED"
    assert [item["version"] for item in registered_step.pending] == [2]


def test_test_only_pending_migration_is_reported_without_inventing_production_steps():
    snapshot = build_health_snapshot(
        _current_inspection(),
        startup_failed=False,
        business_ready=True,
        registry=_test_v2_registry(),
    )
    payload = _payload(snapshot)

    assert snapshot.readiness is False
    assert payload["migration"]["state"] == "MIGRATION_REQUIRED"
    assert payload["migration"]["pending"] == [
        {
            "version": 2,
            "name": "test_only_health_marker",
            "checksum": compute_checksum("health-test-v2"),
        }
    ]
    production = build_health_snapshot(
        _current_inspection(), startup_failed=False, business_ready=True
    )
    assert production.pending == ()


def test_runtime_failure_is_degraded_and_not_ready():
    snapshot = build_health_snapshot(
        _current_inspection(),
        startup_failed=True,
        business_ready=True,
    )
    payload = _payload(snapshot)

    assert snapshot.readiness is False
    assert payload["status"] == "degraded"
    assert snapshot.http_status == 503


def test_payload_never_contains_paths_or_profile_ids():
    snapshot = build_health_snapshot(
        _current_inspection(), startup_failed=False, business_ready=True
    )
    rendered = json.dumps(_payload(snapshot))

    assert "/" not in rendered
    assert "profile-" not in rendered
    assert str(Path(DATABASE_FILE_NAME)) not in rendered
