"""First onboarding save pairs an external data home and survives a cold start."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from quantide.app_factory import create_app
from quantide.data.sqlite import db
from quantide.migrations import CONFIG_MANIFEST_NAME, DATA_MANIFEST_NAME
from quantide.service.init_wizard import init_wizard
from quantide.web.auth.manager import AuthManager
from quantide.web.pages import init_wizard as init_wizard_page
from tests.e2e.support.initialization_sources import complete_initialization_sources
from tests.init_access_support import AccessClient

COLD_START_WORKER = (
    Path(__file__).resolve().parents[1] / "support" / "cold_start_worker.py"
)


def _next_step(client: TestClient, step: int, current_step: int, **form_data):
    payload = {"_current_step": str(current_step), "nav": "next"}
    payload.update(form_data)
    return client.post(f"/init-wizard/step/{step}", data=payload)


def _manifest_id(path: Path) -> str:
    return str(json.loads(path.read_text(encoding="utf-8"))["profile_id"])


def _reset_process_state() -> None:
    db.close()
    db._initialized = False
    init_wizard.reset_state_cache()
    AuthManager._instance = None
    init_wizard_page._set_download_error(None)
    init_wizard_page._set_reconfigure_mode(False)


@pytest.mark.e2e
@pytest.mark.release_gate
def test_first_save_external_home_pairs_and_cold_starts():
    try:
        with (
            TemporaryDirectory() as tmpdir,
            complete_initialization_sources(),
            patch(
                "quantide.service.data_source_access.create_probe_client",
                side_effect=lambda token: AccessClient(),
            ),
        ):
            tmp_path = Path(tmpdir)
            config_home = tmp_path / "config-home"
            data_home = tmp_path / "external-market"
            assert not data_home.exists()

            _reset_process_state()
            app = create_app(
                app_config_dir=config_home, enforce_single_instance=False
            )
            with TestClient(app) as client:
                response = client.get("/init-wizard/", follow_redirects=False)
                assert response.status_code == 200
                response = _next_step(client, 2, 1)
                assert "数据存储位置" in response.text

                # Real step-2 form entry: choose a brand-new external root.
                response = _next_step(
                    client,
                    3,
                    2,
                    app_home=str(data_home),
                    app_port="9130",
                    app_prefix="/quantide",
                    localhost_only="true",
                )
                assert response.status_code == 200
                assert "管理员密码" in response.text

                config_manifest = config_home / CONFIG_MANIFEST_NAME
                data_manifest = data_home / DATA_MANIFEST_NAME
                assert data_manifest.is_file()
                assert _manifest_id(data_manifest) == _manifest_id(config_manifest)

                saved = init_wizard.get_state(force_refresh=True)
                assert Path(saved.app_home).resolve() == data_home.resolve()

                # Saving the same selected root again is an idempotent retry:
                # the published manifest must stay byte-stable.
                before_bytes = data_manifest.read_bytes()
                before_stat = data_manifest.stat()
                retry = _next_step(
                    client,
                    3,
                    2,
                    app_home=str(data_home),
                    app_port="9130",
                    app_prefix="/quantide",
                    localhost_only="true",
                )
                assert retry.status_code == 200
                assert data_manifest.read_bytes() == before_bytes
                assert data_manifest.stat().st_ino == before_stat.st_ino
                assert data_manifest.stat().st_mtime_ns == before_stat.st_mtime_ns

                # Finish the real wizard through the explicit initialization source fixture.
                assert _next_step(
                    client,
                    4,
                    3,
                    admin_password="StrongPass!123",
                    admin_password_confirm="StrongPass!123",
                ).status_code == 200
                assert _next_step(client, 5, 4).status_code == 200
                assert _next_step(
                    client,
                    6,
                    5,
                    epoch="2024-01-01",
                    data_source="tushare",
                    tushare_token="ts-token",
                    history_years="3",
                ).status_code == 200
                assert _next_step(client, 7, 6).status_code == 200
                download = client.post("/init-wizard/download")
                assert "sync-progress-bar" in download.text
                progress_text = client.get("/init-wizard/sync-progress").text
                progress_lines = [
                    line for line in progress_text.splitlines() if line.startswith("data: ")
                ]
                assert progress_lines, progress_text
                progress = json.loads(progress_lines[-1][6:])
                assert progress["completed"] and progress["error"] is None, progress
                complete = client.post("/init-wizard/complete")
                assert "window.location.href = '/'" in complete.text

                completed = init_wizard.get_state(force_refresh=True)
                assert completed.init_completed is True
                assert Path(completed.app_home).resolve() == data_home.resolve()
                assert (data_home / "data" / "bars" / "daily").is_dir()

            # Close SQLite, forget every in-process cache, and boot the real
            # factory in a fresh process. The startup guard, manifest checks and
            # runtime bootstrap therefore see only the files on disk.
            _reset_process_state()
            result_path = tmp_path / "cold-start.json"
            env = {
                **os.environ,
                "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            completed = subprocess.run(
                [
                    sys.executable,
                    str(COLD_START_WORKER),
                    str(config_home),
                    str(result_path),
                ],
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
                check=False,
            )
            assert result_path.is_file(), completed.stdout + completed.stderr
            cold = json.loads(result_path.read_text(encoding="utf-8"))
            assert cold["startup_error"] == "", cold
            assert cold["runtime"] is True, cold
            assert cold["health_status"] == 200, cold
            assert cold["wizard_status"] in (302, 307), cold
            assert (data_home / DATA_MANIFEST_NAME).is_file()
            assert _manifest_id(data_home / DATA_MANIFEST_NAME) == _manifest_id(
                config_home / CONFIG_MANIFEST_NAME
            )
            # Business initialization only used the paired external root.
            assert (data_home / "data" / "bars" / "daily").is_dir()
            assert not (config_home / "data").exists()
    finally:
        _reset_process_state()


@pytest.mark.e2e
def test_first_save_refuses_existing_unpaired_market_directory(tmp_path):
    config_home = tmp_path / "config-home"
    old_home = tmp_path / "old-market"
    keep = old_home / "data" / "calendar.parquet"
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"old-market-bytes")

    _reset_process_state()
    try:
        app = create_app(
            app_config_dir=config_home, enforce_single_instance=False
        )
        with TestClient(app) as client:
            assert client.get("/init-wizard/").status_code == 200
            assert _next_step(client, 2, 1).status_code == 200
            before_home = init_wizard.get_state(force_refresh=True).app_home
            response = _next_step(
                client,
                3,
                2,
                app_home=str(old_home),
                app_port="9130",
                app_prefix="/quantide",
                localhost_only="true",
            )
            assert response.status_code == 200
            assert "未知内容" in response.text
            assert "数据存储位置" in response.text

            state = init_wizard.get_state(force_refresh=True)
            assert state.app_home == before_home
            assert Path(state.app_home).resolve() != old_home.resolve()
            assert not (old_home / DATA_MANIFEST_NAME).exists()
            assert keep.read_bytes() == b"old-market-bytes"
    finally:
        _reset_process_state()
