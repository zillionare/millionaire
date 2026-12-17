"""系统设置 - 数据同步页面测试"""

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
    """数据同步页面测试"""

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
        """页面包含数据同步内容"""
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "数据同步" in resp.text
        assert "行情数据维护" in resp.text

    def test_each_row_posts_only_its_job(self, client, monkeypatch):
        """每行按任务提交，重复点击不会执行或记录两次。"""
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "<table" in resp.text.lower()
        from bs4 import BeautifulSoup

        from quantide.web.pages.system import jobs

        rows = BeautifulSoup(resp.text, "html.parser").select("#jobs-table tr[data-job-id]")
        visible_jobs = set(jobs.PREDEFINED_JOBS) - jobs.HIDDEN_JOB_IDS
        assert {row["data-job-id"] for row in rows} == {*visible_jobs, "minute30"}
        assert "market_snapshot" not in resp.text
        assert "行情快照" not in resp.text
        for row in rows:
            form = row.find("form", action=f"/system/jobs/run/{row['data-job-id']}")
            assert form["method"].lower() == "post"
            assert form.button.get_text(strip=True) == "立即同步"
        assert any(row.get("id") == "minute30-sync" for row in rows)

        # Exercise the rendered action. Re-entry must not run or log the same task twice.
        path = next(row for row in rows if row["data-job-id"] == "calendar_sync").form["action"]
        history = []
        monkeypatch.setattr(jobs, "_save_job_history", lambda *args: history.append(args))

        def sync_calendar():
            assert "正在执行" in jobs._run_job_now("calendar_sync")
            return "calendar refreshed"

        monkeypatch.setattr(jobs.trade_calendar, "update", sync_calendar)
        assert client.get(path, follow_redirects=False).status_code == 405
        assert client.post(path, follow_redirects=False).status_code == 303
        assert [(r[0], r[2], r[3]) for r in history] == [
            ("calendar_sync", "success", "calendar refreshed")
        ]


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
    import threading
    from unittest.mock import MagicMock

    from quantide.web.pages.system import jobs as jobs_mod

    caller = threading.get_ident()
    request = MagicMock()
    request.session = {}
    response = asyncio.run(jobs_mod.sync_all(request))
    assert response.status_code == 403

    called: list[int] = []
    monkeypatch.setattr("quantide.web.pages.system._auth.is_admin", lambda req: True)
    monkeypatch.setattr(jobs_mod, "_save_job_history", lambda *a, **k: None)
    monkeypatch.setattr(
        jobs_mod.maintenance,
        "maintain_data",
        lambda: called.append(threading.get_ident()) or "ok",
    )
    response = asyncio.run(jobs_mod.sync_all(request))
    assert len(called) == 1 and called[0] != caller
    assert response.status_code == 303
