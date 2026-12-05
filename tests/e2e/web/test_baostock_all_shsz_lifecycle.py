"""AC-6007: real all_shsz lifecycle — background job is never reported finished.

The test drives only user-reachable paths: wizard step 5 selection, the real
``/init-wizard/download`` route, the real ``/init-wizard/sync-progress`` SSE
endpoint and the real ``/system/datasource/`` page, using the fixture-backed
offline source universe.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.support.initialization_sources import complete_initialization_sources

pytestmark = [pytest.mark.e2e]

REMOTE_NOTE = "远端剩余预算无法展示"


def _next_step(client, step: int, current_step: int, **form_data):
    payload = {"_current_step": str(current_step), "nav": "next"}
    payload.update(form_data)
    return client.post(f"/init-wizard/step/{step}", data=payload)


def _advance(client, market_home, minute30_mode: str) -> None:
    assert client.get("/init-wizard/", follow_redirects=False).status_code == 200
    assert _next_step(client, 2, 1).status_code == 200
    assert (
        _next_step(
            client,
            3,
            2,
            app_home=str(market_home),
            app_port="9130",
            app_prefix="/quantide",
            localhost_only="true",
        ).status_code
        == 200
    )
    assert (
        _next_step(
            client,
            4,
            3,
            admin_password="StrongPass!123",
            admin_password_confirm="StrongPass!123",
        ).status_code
        == 200
    )
    assert _next_step(client, 5, 4).status_code == 200
    response = _next_step(
        client,
        6,
        5,
        epoch="2024-01-01",
        data_source="tushare",
        tushare_token="stub-token",
        history_years="1",
        minute30_mode=minute30_mode,
    )
    assert response.status_code == 200
    assert "配置实时行情数据源" in response.text
    response = _next_step(client, 7, 6)
    assert "开始下载历史数据" in response.text


def _sse_frames(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


def _wait_until(predicate, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


@pytest.mark.release_gate
def test_all_shsz_background_job_is_visible_and_not_reported_finished():
    from quantide.service.init_wizard import init_wizard
    from quantide.web.pages import wizard_state, wizard_sync

    release = threading.Event()
    minute_started = threading.Event()
    real_wait = wizard_sync.wait_for_sync

    async def _wait(task_id, on_progress, service):
        task = service.get_task(task_id)
        params = json.loads(task.params) if task and task.params else {}
        if params.get("include_minute"):
            minute_started.set()
            on_progress(task)
            while not release.is_set():
                await asyncio.sleep(0.05)
            await real_wait(task_id, on_progress, service)
            return
        await real_wait(task_id, on_progress, service)

    with (
        init_wizard_e2e_session() as session,
        complete_initialization_sources(),
        pytest.MonkeyPatch.context() as monkeypatch,
    ):
        monkeypatch.setattr(wizard_sync, "wait_for_sync", _wait)
        _advance(session.client, session.market_home, minute30_mode="all_shsz")

        response = session.client.post(
            "/init-wizard/download",
            data={
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "stub-token",
                "history_years": "1",
                "minute30_mode": "all_shsz",
            },
        )
        assert response.status_code == 200
        assert "sync-progress-bar" in response.text
        assert 'id="sync-minute30"' in response.text
        assert 'id="sync-usage"' in response.text
        assert "本地观测" in response.text
        assert REMOTE_NOTE in response.text

        assert minute_started.wait(25), "the all_shsz background task never started"
        _wait_until(lambda: init_wizard.get_state(force_refresh=True).init_completed)

        # Sign in as the admin created in step 3 to reach the durable page.
        login = session.client.post(
            "/auth/login",
            data={"username": "admin", "password": "StrongPass!123"},
            follow_redirects=False,
        )
        assert login.status_code == 303

        # While the job is still running, the durable page must say so.
        page = session.client.get("/system/datasource/", follow_redirects=False)
        assert page.status_code == 200
        assert "30 分钟线" in page.text
        assert "正在后台下载" in page.text
        assert "主初始化完成不代表" in page.text
        assert REMOTE_NOTE in page.text
        assert str(session.app_config_dir) not in page.text

        # Release the background job shortly after the stream starts so the real
        # SSE route terminates; the first frame is captured while it still runs.
        threading.Timer(1.0, release.set).start()
        stream = session.client.get("/init-wizard/sync-progress?force=true")
        assert stream.status_code == 200
        frames = _sse_frames(stream.text)
        assert frames, stream.text[:500]

        first = frames[0]
        assert first["completed"] is True, "core initialization is finished"
        assert first["minute30"]["mode"] == "all_shsz"
        assert first["minute30"]["running"] is True
        assert first["minute30"]["done"] is False
        assert first["minute30"]["completed"] is False
        assert "本地观测" in first["minute30"]["usage"]
        assert REMOTE_NOTE in first["minute30"]["usage"]
        assert "/" not in first["minute30"]["usage"]

        last = frames[-1]
        assert last["minute30"]["done"] is True
        assert last["minute30"]["running"] is False
        assert last["minute30"]["error"] is None

        _wait_until(lambda: wizard_state._sync_status.get("minute30_running") is False)
        done_page = session.client.get("/system/datasource/", follow_redirects=False)
        assert "30 分钟线" in done_page.text
        assert "后台下载已完成" in done_page.text


@pytest.mark.release_gate
def test_none_mode_reports_no_background_job():
    from quantide.service.init_wizard import init_wizard

    with init_wizard_e2e_session() as session, complete_initialization_sources():
        _advance(session.client, session.market_home, minute30_mode="none")

        response = session.client.post(
            "/init-wizard/download",
            data={
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "stub-token",
                "history_years": "1",
                "minute30_mode": "none",
            },
        )
        assert response.status_code == 200

        _wait_until(lambda: init_wizard.get_state(force_refresh=True).init_completed)
        stream = session.client.get("/init-wizard/sync-progress?force=true")
        frames = _sse_frames(stream.text)
        assert frames[-1]["completed"] is True
        assert frames[-1]["minute30"]["mode"] == "none"
        assert frames[-1]["minute30"]["running"] is False
        assert frames[-1]["minute30"]["done"] is False
