"""Version-aware public ``/api/health`` against the real app factory.

Each case boots the real factory on an isolated config root outside the source
checkout, then reads the endpoint through ``TestClient``. The snapshot is taken
at startup from the verified profile, so health requests never reopen SQLite,
probe locks or create sidecars; the tests assert that with file snapshots.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quantide.app_factory import create_app
from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP
from quantide.data.sqlite import db
from quantide.migrations import (
    PRODUCTION_REGISTRY,
    initialize_v1_profile,
)
from quantide.service.health_acceptance import HealthExpectation, check_health
from quantide.service.init_wizard import init_wizard
from quantide.service.registry import BrokerRegistry
from quantide.storage_versions import get_version_info
from quantide.web.auth.manager import AuthManager
from tests.e2e.support.system_settings_session import offline_startup_maintenance

pytestmark = pytest.mark.e2e

WORKER = Path(__file__).resolve().parents[1] / "support" / "health_worker.py"
DATABASE_FILE_NAME = "quantide.db"


def _reset_process_state() -> None:
    db.close()
    db._initialized = False
    init_wizard.reset_state_cache()
    AuthManager._instance = None


def _snapshot(*roots: Path) -> dict[str, bytes]:
    state: dict[str, bytes] = {}
    for root in roots:
        if not root.exists():
            continue
        for item in sorted(root.rglob("*")):
            key = f"{root.name}/{item.relative_to(root)}"
            state[key] = item.read_bytes() if item.is_file() else b"<dir>"
    return state


def _current_profile(tmp_path: Path) -> tuple[Path, Path]:
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir()
    data_home.mkdir()
    initialize_v1_profile(config_home, data_home=data_home)
    return config_home, data_home


def _mark_initialized(config_home: Path, data_home: Path) -> None:
    """Persist the wizard completion fact before the factory reads the profile."""
    with sqlite3.connect(config_home / DATABASE_FILE_NAME) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO app_state "
            "(id, init_completed, init_step, app_home) VALUES (1, 1, ?, ?)",
            (WIZARD_FINAL_STEP, str(data_home)),
        )


def _assert_no_sensitive_values(payload: dict[str, object], *roots: Path) -> None:
    rendered = json.dumps(payload)
    for root in roots:
        assert str(root) not in rendered
    assert "profile-" not in rendered
    assert "secret" not in rendered.lower()
    assert "token" not in rendered.lower()
    assert "startup_error" not in rendered


def test_existing_current_profile_reports_real_versions_without_writes(
    tmp_path, monkeypatch
):
    config_home, data_home = _current_profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    versions = get_version_info()
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            before = _snapshot(config_home, data_home)
            with TestClient(app) as client:
                response = client.get("/api/health")
                payload = json.loads(response.text)
                after = _snapshot(config_home, data_home)
    finally:
        _reset_process_state()

    assert response.status_code == 200
    assert payload["status"] == "ok"
    assert payload["pid"] == os.getpid()
    assert payload["edition"] == "millionaire"
    assert payload["readiness"] is True
    assert payload["business_ready"] is False
    assert payload["version"]["app"] == versions.app_version
    assert payload["version"]["db_schema"] == 1
    assert payload["version"]["config"] == 1
    assert payload["version"]["data_layout"] == 1
    assert payload["version"]["plugin_api"] == versions.plugin_api_version
    assert payload["version"]["model_format"] == versions.model_format_version
    assert payload["version"]["cli_schema"] == versions.cli_schema_version
    assert payload["version"]["skill"] == versions.skill_version
    assert payload["migration"] == {"state": "CURRENT", "pending": []}
    assert PRODUCTION_REGISTRY.latest_version == 1
    # The real payload must satisfy the strict installer consumer contract.
    assert check_health(payload, HealthExpectation.from_current()) is None
    assert after == before
    _assert_no_sensitive_values(payload, config_home, data_home)


def test_first_run_wizard_is_ready_but_not_business_ready(tmp_path):
    config_home = tmp_path / "config-home"
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            with TestClient(app) as client:
                response = client.get("/api/health")
                payload = json.loads(response.text)
                wizard = client.get("/init-wizard/", follow_redirects=False)
    finally:
        _reset_process_state()

    assert wizard.status_code == 200
    assert response.status_code == 200
    assert payload["status"] == "ok"
    assert payload["readiness"] is True
    assert payload["business_ready"] is False
    assert payload["version"]["db_schema"] == 1
    assert payload["migration"] == {"state": "CURRENT", "pending": []}
    # First-run installs are web/storage ready even before the wizard finishes.
    assert check_health(payload, HealthExpectation.from_current()) is None
    assert (config_home / DATABASE_FILE_NAME).is_file()
    _assert_no_sensitive_values(payload, config_home)


def test_health_requests_do_not_reinspect_or_write_storage(tmp_path, monkeypatch):
    config_home, data_home = _current_profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )

            def forbidden(*args, **kwargs):
                raise AssertionError("health must not inspect storage again")

            monkeypatch.setattr(
                "quantide.app_factory.inspect_startup_profile", forbidden
            )
            monkeypatch.setattr(
                "quantide.app_factory.inspect_open_startup_profile", forbidden
            )
            monkeypatch.setattr(
                "quantide.app_factory.build_health_snapshot", forbidden
            )
            with TestClient(app) as client:
                # Startup/lifespan may open tables once; the health requests
                # themselves must not change either profile root.
                before = _snapshot(config_home, data_home)
                payloads = [
                    json.loads(client.get("/api/health").text) for _ in range(3)
                ]
                after = _snapshot(config_home, data_home)
    finally:
        _reset_process_state()

    assert [item["migration"]["state"] for item in payloads] == [
        "CURRENT",
        "CURRENT",
        "CURRENT",
    ]
    assert after == before


def test_non_current_or_unverified_snapshot_is_blocked(tmp_path, monkeypatch):
    config_home, data_home = _current_profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    from quantide.data.schema_guard import (
        ManifestInspection,
        SchemaInspection,
        StorageInspection,
        StorageState,
    )
    from quantide.service.health import build_health_snapshot

    unverified = StorageInspection(
        state=StorageState.CURRENT,
        database=SchemaInspection(
            StorageState.CURRENT, 1, 1, None, "", checksums_verified=False
        ),
        config=ManifestInspection(StorageState.CURRENT, 1, ""),
        data=ManifestInspection(StorageState.CURRENT, 1, ""),
        detail="",
    )
    newer = StorageInspection(
        state=StorageState.CURRENT,
        database=SchemaInspection(
            StorageState.CURRENT, 1, 1, None, "", checksums_verified=True
        ),
        config=ManifestInspection(StorageState.CURRENT, 2, ""),
        data=ManifestInspection(StorageState.CURRENT, 1, ""),
        detail="",
    )
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            with TestClient(app) as client:
                for inspection in (unverified, newer):
                    app.state.health = build_health_snapshot(
                        inspection,
                        startup_failed=False,
                        business_ready=True,
                    )
                    response = client.get("/api/health")
                    payload = json.loads(response.text)
                    assert response.status_code == 503
                    assert payload["status"] == "blocked"
                    assert payload["readiness"] is False
    finally:
        _reset_process_state()


def test_missing_verification_snapshot_is_not_ready(tmp_path, monkeypatch):
    config_home, data_home = _current_profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            del app.state.health
            with TestClient(app) as client:
                response = client.get("/api/health")
                payload = json.loads(response.text)
    finally:
        _reset_process_state()

    assert response.status_code == 503
    assert payload["status"] == "degraded"
    assert payload["readiness"] is False
    assert payload["migration"] == {"state": "UNKNOWN", "pending": []}
    assert payload["version"]["db_schema"] is None


def test_business_ready_reflects_completed_wizard_state(tmp_path, monkeypatch):
    config_home, data_home = _current_profile(tmp_path)
    _mark_initialized(config_home, data_home)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    monkeypatch.setattr(
        "quantide.app_factory._bootstrap_application_runtime",
        lambda *_args, **_kwargs: (None, BrokerRegistry(), ""),
    )
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            with TestClient(app) as client:
                response = client.get("/api/health")
                payload = json.loads(response.text)
    finally:
        _reset_process_state()

    assert response.status_code == 200
    assert payload["readiness"] is True
    assert payload["business_ready"] is True


def test_degraded_runtime_keeps_old_fields_and_no_error_text(tmp_path, monkeypatch):
    config_home = tmp_path / "config-home"
    empty_data = tmp_path / "empty-data"
    empty_data.mkdir()
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(empty_data))
    monkeypatch.setattr(
        "quantide.app_factory._bootstrap_application_runtime",
        lambda *_args, **_kwargs: (None, BrokerRegistry(), "boom /secret/path"),
    )
    _reset_process_state()
    try:
        with offline_startup_maintenance():
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            with TestClient(app) as client:
                response = client.get("/api/health")
                payload = json.loads(response.text)
    finally:
        _reset_process_state()

    assert response.status_code == 503
    assert payload["status"] == "degraded"
    assert payload["pid"] == os.getpid()
    assert payload["edition"] == "millionaire"
    assert payload["readiness"] is False
    assert "boom" not in response.text
    assert "/secret/path" not in response.text


def test_incompatible_profile_still_refuses_to_start(tmp_path):
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    with sqlite3.connect(config_home / DATABASE_FILE_NAME) as connection:
        connection.execute("CREATE TABLE old_orders (id INTEGER PRIMARY KEY)")
    before = _snapshot(config_home)
    _reset_process_state()
    try:
        with pytest.raises(Exception) as caught:
            create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _reset_process_state()

    assert "UNVERSIONED_LEGACY" in str(getattr(caught.value, "state", caught.value))
    assert _snapshot(config_home) == before


def test_fresh_process_reports_verified_versions_and_no_secrets(tmp_path):
    config_home = tmp_path / "config-home"
    result_path = tmp_path / "health.json"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("QUANTIDE_")
    }
    home = tmp_path / "home"
    home.mkdir()
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        }
    )
    completed = subprocess.run(
        [sys.executable, str(WORKER), str(config_home), str(result_path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result_path.is_file(), completed.stdout + completed.stderr
    result = json.loads(result_path.read_text(encoding="utf-8"))
    payload = result["health"]

    assert result["startup_error"] == ""
    assert payload["status"] == "ok"
    assert payload["readiness"] is True
    assert payload["business_ready"] is False
    assert payload["version"]["db_schema"] == 1
    assert payload["migration"]["state"] == "CURRENT"
    _assert_no_sensitive_values(payload, config_home)
