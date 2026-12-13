"""系统设置 - 数据源页面测试"""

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


class TestDatasourcePage:
    """数据源页面测试"""

    def test_datasource_page_ok(self, client):
        """页面返回 200"""
        resp = client.get("/system/datasource/", follow_redirects=True)
        assert resp.status_code == 200

    def test_datasource_redirect(self, client):
        """不带尾部斜杠时 303 重定向"""
        resp = client.get("/system/datasource", follow_redirects=False)
        assert resp.status_code == 303
        assert "/system/datasource/" in resp.headers["location"]

    def test_datasource_has_layout(self, client):
        """页面包含布局元素（header, sidebar）"""
        resp = client.get("/system/datasource/", follow_redirects=True)
        assert "<nav" in resp.text.lower()
        assert "<aside" in resp.text.lower()

    def test_datasource_has_content(self, client):
        """页面包含数据源内容"""
        resp = client.get("/system/datasource/", follow_redirects=True)
        assert "数据源" in resp.text
        assert "Tushare" in resp.text

    def test_datasource_has_no_data_status(self, client):
        """数据状态由运行时监控页展示。"""
        resp = client.get("/system/datasource/", follow_redirects=True)
        assert "数据状态" not in resp.text
        assert "最近同步记录" not in resp.text

    def test_datasource_has_no_sync_button(self, client):
        """手动同步已迁到「系统设置 → 数据同步」"""
        resp = client.get("/system/datasource/", follow_redirects=True)
        assert "手动同步全部数据" not in resp.text
        assert "sync-minute30-all" not in resp.text
        assert "自定义数据源" in resp.text

    def test_datasource_has_no_demo_or_risk_extension_cards(self, client):
        resp = client.get("/system/datasource/", follow_redirects=True)
        assert "离线体验数据包" not in resp.text
        assert "用户风控扩展" not in resp.text

    def test_data_status_is_on_monitor_not_history(self, client):
        market = client.get("/system/market/", follow_redirects=True)
        assert "数据查询" in market.text and ">数据状态</h3>" not in market.text
        monitor = client.get("/system/runtime-monitor/", follow_redirects=True)
        assert monitor.status_code == 200
        assert ">数据状态</h3>" in monitor.text and "日线数据" in monitor.text

    def test_jobs_page_has_manual_full_sync(self, client):
        resp = client.get("/system/jobs/", follow_redirects=True)
        assert "手动同步全部数据" in resp.text
