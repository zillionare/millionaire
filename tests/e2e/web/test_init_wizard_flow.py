"""End-to-end tests for the init-wizard user journey."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
import json
from unittest.mock import patch

import pytest

from quantide.service.init_wizard import init_wizard
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session


def _next_step(client, step: int, current_step: int, **form_data):
    payload = {"_current_step": str(current_step), "nav": "next"}
    payload.update(form_data)
    return client.post(f"/init-wizard/step/{step}", data=payload)


def _parse_sync_progress_payload(response_text: str) -> dict:
    lines = [line for line in response_text.splitlines() if line.startswith("data: ")]
    assert lines, response_text
    return json.loads(lines[-1][6:])


def _advance_to_runtime_step(client, market_home) -> None:
    response = client.get("/init-wizard/", follow_redirects=False)
    assert response.status_code == 200
    assert "欢迎使用 Millionaire!" in response.text

    response = _next_step(client, 2, 1)
    assert response.status_code == 200
    assert "数据存储位置" in response.text

    response = _next_step(
        client,
        3,
        2,
        app_home=str(market_home),
        app_port="9130",
        app_prefix="/quantide",
        localhost_only="true",
    )
    assert response.status_code == 200
    assert "管理员密码" in response.text

    response = _next_step(
        client,
        4,
        3,
        admin_password="StrongPass!123",
        admin_password_confirm="StrongPass!123",
    )
    assert response.status_code == 200
    assert "要使用 AI 助手，您需要配置大模型提供商。" in response.text

    response = _next_step(client, 5, 4)
    assert response.status_code == 200
    assert "Tushare 访问密钥" in response.text
    assert "内置离线体验数据包" not in response.text


@pytest.mark.e2e
@pytest.mark.release_gate
def test_init_wizard_happy_path_defers_download_until_after_source_configuration():
    from tests.e2e.support.initialization_sources import complete_initialization_sources

    with init_wizard_e2e_session() as session, complete_initialization_sources():
        _advance_to_runtime_step(session.client, session.market_home)
        response = _next_step(
            session.client,
            6,
            5,
            epoch="2024-01-01",
            data_source="tushare",
            tushare_token="ts-token",
            history_years="3",
        )
        assert "配置实时行情数据源" in response.text
        assert not init_wizard.get_state().init_completed
        response = _next_step(session.client, 7, 6)
        assert "开始下载历史数据" in response.text
        assert not init_wizard.get_state().gateway_enabled
        response = session.client.post("/init-wizard/download")
        assert "sync-progress-bar" in response.text
        payload = _parse_sync_progress_payload(
            session.client.get("/init-wizard/sync-progress").text
        )
        assert payload["completed"] and payload["error"] is None
        response = session.client.post("/init-wizard/complete")
        assert "window.location.href = '/'" in response.text
        state = init_wizard.get_state(force_refresh=True)
        assert state.init_completed and state.init_step == 7
        assert state.tushare_token == "ts-token"
        assert state.history_years == 3
        response = session.client.get("/init-wizard/", follow_redirects=False)
        assert response.status_code in (302, 307)
        assert response.headers["location"] == "/"


@pytest.mark.e2e
def test_init_wizard_download_validation_stays_on_data_setup():
    with init_wizard_e2e_session() as session:
        _advance_to_runtime_step(session.client, session.market_home)

        response = session.client.post(
            "/init-wizard/download",
            data={
                "epoch": "not-a-date",
                "data_source": "auto",
                "tushare_token": "   ",
                "history_years": "1",
            },
        )
        assert response.status_code == 200
        assert "下载前参数校验失败" in response.text
        assert "Tushare 访问密钥" in response.text


@pytest.mark.e2e
@pytest.mark.release_gate
def test_init_wizard_download_success_reports_completed_progress():
    stages = []
    with (
        init_wizard_e2e_session() as session,
        # This test pins the *core* stage list; the optional 30-minute download
        # has its own tests and would add minute stages here.
        patch(
            "quantide.web.pages.wizard_sync._minute30_request",
            lambda state: SimpleNamespace(downloads=False, assets=()),
        ),
        patch("quantide.data.init_data", lambda home, init_db=True: None),
        patch("quantide.web.pages.wizard_sync.calendar.update", lambda: None),
        patch(
            "quantide.web.pages.wizard_sync.calendar.last_trade_date",
            lambda: datetime.date(2024, 12, 31),
        ),
        patch(
            "quantide.service.data_sync.data_sync_service._run_stage",
            side_effect=lambda stage, params, task_id=None: stages.append(stage),
        ),
    ):
        _advance_to_runtime_step(session.client, session.market_home)

        response = _next_step(
            session.client,
            6,
            5,
            epoch="2024-01-01",
            data_source="tushare",
            tushare_token="ts-token",
            history_years="1",
        )
        assert "配置实时行情数据源" in response.text
        response = _next_step(session.client, 7, 6)
        assert "开始下载历史数据" in response.text

        response = session.client.post(
            "/init-wizard/download",
            data={
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "ts-token",
                "history_years": "1",
            },
        )
        assert response.status_code == 200
        assert "sync-progress-bar" in response.text
        assert "开始下载历史数据" in response.text, (
            "Closing a failed download must leave a retry action"
        )
        progress_script = session.client.get("/static/init-wizard-progress.js")
        assert progress_script.status_code == 200
        assert "/init-wizard/sync-progress" in progress_script.text

        progress_response = session.client.get("/init-wizard/sync-progress?force=true")
        assert progress_response.status_code == 200
        payload = _parse_sync_progress_payload(progress_response.text)
        assert payload["completed"] is True
        assert payload["error"] is None
        assert payload["stage"] == "初始化数据下载完成"
        from quantide.data.models.sync_task import SYNC_STAGES

        expected_stages = list(SYNC_STAGES)
        # Entering the runtime starts the independent low-priority maintenance
        # task. Its mocked stage callback may append concurrently, so assert the
        # initialization pipeline remains an ordered subsequence of the calls.
        cursor = iter(stages)
        assert all(any(stage == expected for stage in cursor) for expected in expected_stages)

        state = init_wizard.get_state(force_refresh=True)
        assert state.init_completed is True
        assert state.tushare_token == "ts-token"
        assert state.history_years == 1

        complete_response = session.client.post("/init-wizard/complete")
        assert complete_response.status_code == 200
        assert "window.location.href = '/'" in complete_response.text


@pytest.mark.e2e
@pytest.mark.release_gate
def test_legacy_stub_switch_cannot_enable_fixtures_on_the_wizard(monkeypatch):
    """AC-6008: the retired env switch must not change the wizard's real path."""
    from quantide.config.dev_stubs import DEV_STUBS_ENV_VAR, reset_dev_stub_runtime_for_tests

    monkeypatch.setenv(DEV_STUBS_ENV_VAR, "1")
    reset_dev_stub_runtime_for_tests()
    try:
        with init_wizard_e2e_session() as session:
            response = session.client.get("/init-wizard/", follow_redirects=False)
            assert response.status_code == 200
            assert "配置数据源并检查账号权限" in response.text
            assert "开发 Stub" not in response.text

            _advance_to_runtime_step(session.client, session.market_home)
            data_step = session.client.get("/init-wizard/step/5")
            assert data_step.status_code == 200
            assert "Tushare 访问密钥" in data_step.text
            assert "当前进程已启用开发 Stub 模式" not in data_step.text
            assert "/init-wizard/download" not in data_step.text
            assert "/init-wizard/step/6" in data_step.text

            refused = session.client.post("/init-wizard/complete")
            assert refused.status_code == 200
            assert "请先完成历史数据下载" in refused.text
            assert not init_wizard.get_state(force_refresh=True).init_completed
    finally:
        reset_dev_stub_runtime_for_tests()
