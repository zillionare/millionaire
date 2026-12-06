"""系统设置 - 定时任务页面测试"""

import pytest
from starlette.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    """创建测试客户端"""
    from quantide.app_factory import create_app
    from tests.e2e.support.auth_fixture import sign_in_test_admin
    from tests.e2e.support.system_settings_session import offline_startup_maintenance

    # App boot may schedule an immediate historical catch-up; this page contract
    # must never start a real data-provider request.
    with offline_startup_maintenance():
        app = create_app(enforce_single_instance=False)
        with TestClient(app) as c:
            sign_in_test_admin(c)
            yield c


class TestJobsPage:
    """定时任务页面测试"""

    def test_jobs_page_ok(self, client):
        """页面返回 200"""
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert resp.status_code == 200

    def test_jobs_redirect(self, client):
        """不带尾部斜杠时 303 重定向"""
        resp = client.get("/system/jobs", follow_redirects=False)
        assert resp.status_code == 303
        assert "/system/jobs/" in resp.headers["location"]

    def test_jobs_has_layout(self, client):
        """页面包含布局元素（header, sidebar）"""
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "<nav" in resp.text.lower()
        assert "<aside" in resp.text.lower()

    def test_jobs_has_content(self, client):
        """页面包含定时任务内容"""
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "定时任务" in resp.text
        assert "每日数据维护" in resp.text

    def test_jobs_has_table(self, client):
        """页面包含任务表格"""
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "<table" in resp.text.lower()
        assert "任务名称" in resp.text
        assert "状态" in resp.text


class TestManualFullSync:
    """「手动同步全部数据」单一入口。"""

    def test_jobs_page_has_manual_full_sync(self, client):
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "手动同步全部数据" in resp.text
        assert 'action="/system/jobs/sync-all"' in resp.text

    def test_sync_all_runs_daily_bars_sync_and_flashes(self, client):
        from quantide.web.pages.system import jobs as jobs_mod

        calls: list[str] = []

        def _spy() -> str:
            calls.append("sync")
            return "数据维护完成 1 个窗口"

        saved: list[tuple] = []
        original_sync = jobs_mod.maintenance.maintain_data
        original_save = jobs_mod._save_job_history
        jobs_mod.maintenance.maintain_data = _spy
        jobs_mod._save_job_history = lambda *args, **kwargs: saved.append((args, kwargs))
        try:
            resp = client.post("/system/jobs/sync-all", follow_redirects=False)
        finally:
            jobs_mod.maintenance.maintain_data = original_sync
            jobs_mod._save_job_history = original_save

        assert resp.status_code == 303
        assert calls == ["sync"]
        assert saved and saved[0][0][0] == "daily_bars_sync"
        assert "message=" in resp.headers["location"]

    def test_sync_all_failure_flashes_error(self, client):
        from quantide.web.pages.system import jobs as jobs_mod

        def _boom() -> str:
            raise RuntimeError("provider offline")

        saved: list[tuple] = []
        original_sync = jobs_mod.maintenance.maintain_data
        original_save = jobs_mod._save_job_history
        jobs_mod.maintenance.maintain_data = _boom
        jobs_mod._save_job_history = lambda *args, **kwargs: saved.append((args, kwargs))
        try:
            resp = client.post("/system/jobs/sync-all", follow_redirects=False)
        finally:
            jobs_mod.maintenance.maintain_data = original_sync
            jobs_mod._save_job_history = original_save

        assert resp.status_code == 303
        assert saved and saved[0][0][2] == "error"
        location = resp.headers["location"]
        assert "tone=error" in location
        assert "provider%20offline" in location or "provider+offline" in location


def test_sync_all_requires_admin_and_runs_off_the_event_loop(monkeypatch):
    """手动同步必须是管理员操作，且用线程执行以免阻塞事件循环。"""
    import asyncio
    import inspect
    from unittest.mock import MagicMock

    from quantide.web.pages.system import jobs as jobs_mod

    source = inspect.getsource(jobs_mod.sync_all)
    assert "require_admin(req)" in source
    assert "asyncio.to_thread(maintenance.maintain_data)" in source

    request = MagicMock()
    request.session = {}
    response = asyncio.run(jobs_mod.sync_all(request))
    assert response.status_code == 403

    called: list[str] = []
    monkeypatch.setattr(
        "quantide.web.pages.system._auth.is_admin", lambda req: True
    )
    monkeypatch.setattr(jobs_mod, "_save_job_history", lambda *a, **k: None)
    monkeypatch.setattr(
        jobs_mod.maintenance,
        "maintain_data",
        lambda: called.append("sync") or "ok",
    )
    response = asyncio.run(jobs_mod.sync_all(request))
    assert called == ["sync"]
    assert response.status_code == 303
