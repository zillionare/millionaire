"""Exercise the actual root router and both HTTP form submissions, offline."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.e2e.support.system_settings_session import system_settings_e2e_session


@pytest.fixture(scope="module")
def client():
    with system_settings_e2e_session() as session:
        yield session.client


def test_integrity_menu_and_gap_link_preserve_actual_dates(client, monkeypatch):
    from quantide.service.data_coverage import CoverageGap
    from quantide.service.data_gaps import DataGapRecord, DataGapStore

    assert 'href="/data/market/"' in client.get("/system/market/").text
    dates = (dt.date(2005, 1, 4), dt.date(2008, 3, 31))
    report = SimpleNamespace(blocking_gaps=[CoverageGap("daily_bars", dates)])
    monkeypatch.setattr(
        "quantide.service.data_coverage.build_coverage_report", lambda *a, **kw: report
    )
    monkeypatch.setattr(
        DataGapStore,
        "_load",
        lambda self: [
            DataGapRecord("daily_bars", *dates, "retry", retryable=True),
            DataGapRecord("index_bars", *dates, "other"),
        ],
    )
    overview = client.get("/data/market/").text
    assert "日线完整性" in overview and "?tab=browse" not in overview
    assert 'href="/data/market/?tab=verify"' in overview
    assert 'href="/data/market/?tab=update"' in overview
    assert "无法自动补全" not in overview and "不可补全" not in overview
    query = "tab=update&start_date=2005-01-04&end_date=2008-03-31"
    assert "/data/market/?" + query.replace("&", "&amp;") in overview
    update = client.get("/data/market?" + query)
    assert update.history[0].headers["location"] == "/data/market/?" + query
    assert "手动补全行情数据" in update.text
    assert 'value="2005-01-04"' in update.text and 'value="2008-03-31"' in update.text
    assert 'hx-post="/data/market/do-update"' in update.text


def test_legacy_browser_routes_to_single_quote_browser(client):
    res = client.get(
        "/data/market/?tab=browse&asset=600000.SH&start=2024-01-03&end=2024-01-18",
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert (
        res.headers["location"]
        == "/system/market/?code=600000.SH&start_date=2024-01-03&end_date=2024-01-18"
    )


def test_verify_submits_user_inputs_through_fast_html(client, monkeypatch):
    verify = client.get("/data/market?tab=verify")
    assert "数据一致性校验" in verify.text and 'hx-post="/data/market/do-verify"' in verify.text
    check = Mock(return_value=dict(assets=1, missing=0, invalid=0, examples=[]))
    monkeypatch.setattr("quantide.service.data_verification.verify_daily_history", check)
    response = client.post(
        "/data/market/do-verify",
        headers={"HX-Request": "true"},
        data={"assets": "600000.sh", "start_year": "2023", "end_year": "2025"},
    )
    assert response.status_code == 200 and "已校验 1 个标的" in response.text
    check.assert_called_once_with(dt.date(2023, 1, 1), dt.date(2025, 12, 31), ["600000.SH"])


def test_update_submits_range_and_streams_completion(client, monkeypatch):
    from quantide.web.pages import data_market

    monkeypatch.setattr(
        data_market, "_sync_status", dict(data_market.new_sync_status(), completed=True)
    )
    service = Mock()
    service.create_task.return_value.task_id = "ui-task"
    service.run.return_value = True
    service.get_task.return_value = SimpleNamespace(progress=100, status="done", message="ok")
    monkeypatch.setattr("quantide.service.data_sync.data_sync_service", service)
    response = client.post(
        "/data/market/do-update",
        headers={"HX-Request": "true"},
        data={"start_date": "2024-01-01", "end_date": "2024-04-30", "index_codes": "000300.SH"},
    )
    assert response.status_code == 200 and "/data/market/sync-progress" in response.text
    progress = client.get("/data/market/sync-progress")
    assert '"completed": true' in progress.text
    params = service.create_task.call_args.args[0]
    assert (params.start_date, params.end_date) == (dt.date(2024, 1, 1), dt.date(2024, 4, 30))
    assert params.index_codes == ["000300.SH"] and not params.include_minute
    service.run.assert_called_once_with("ui-task")


def test_both_integrity_entries_live_under_operations(client):
    from quantide.web.layouts.main import SYSTEM_MAINTENANCE_MENU

    menus = {m["title"]: {c["url"] for c in m["children"]} for m in SYSTEM_MAINTENANCE_MENU}
    integrity = {"/data/market", "/data/market/minute30"}
    assert integrity <= menus["运行保障"] and not integrity & menus["数据查询"]
    assert "/system/market" in menus["数据查询"]
    quote = client.get(
        "/system/market/?interval=30m&code=600000.SH&start_date=2024-01-02&end_date=2024-01-03"
    )
    assert (
        "/data/market/minute30?assets=600000.SH&amp;start_date=2024-01-02&amp;end_date=2024-01-03"
        in quote.text
    )
    page = client.get(
        "/data/market/minute30?assets=600000.SH&start_date=2024-01-02&end_date=2024-01-03"
    )
    assert page.status_code == 200 and "30 分钟线完整性" in page.text
    assert 'hx-get="/data/market/minute30/check"' in page.text and 'value="600000.SH"' in page.text
    assert 'href="/system/jobs/#minute30-sync"' in page.text and "17:30" in page.text
    params = {"assets": "600000.SH", "start_date": "2024-01-02", "end_date": "2024-01-03"}
    result = client.get(
        "/data/market/minute30/check", params=params, headers={"HX-Request": "true"}
    )
    assert result.status_code == 200 and "全天缺失" in result.text and "查看行情" in result.text
    assert "interval=30m&amp;code=600000.SH" in result.text
    bad = client.get("/data/market/minute30/check?start_date=2024-99-99")
    assert "请填写有效的开始和结束日期" in bad.text


@pytest.mark.parametrize("path", ["/data/market/", "/data/market/minute30"])
def test_integrity_tabs_and_compact_controls(client, path):
    from lxml import html

    overview = html.fromstring(client.get(path).text)
    for key, name in [("overview", "概要"), ("verify", "数据校验"), ("update", "手动补全")]:
        url = f"{path}?tab={key}"
        assert overview.xpath("//a[@href=$url and normalize-space()=$name]", url=url, name=name)
        page = client.get(url, follow_redirects=False)
        assert page.status_code == 200
        tree = html.fromstring(page.text)
        assert tree.xpath('//a[@aria-current="page" and normalize-space()=$name]', name=name)
        if key == "verify":
            (form,) = tree.xpath('//form[contains(@class,"integrity-fields")]')
            (label,) = form.xpath('label[input[@name="assets"]]')
            assert label.text_content().strip() == "指定证券" and label.get("title")
            assert form.xpath('label/input[@type="date"]/@name') == ["start_date", "end_date"]
            (button,) = form.xpath('button[@type="submit"]')
            assert button.text_content().strip() == "校验完整性" and "w-full" not in button.get(
                "class"
            )
            assert not form.xpath('.//*[@id="verify-spinner"]')
        elif key == "overview":
            assert "存储占用" in page.text and "浏览行情数据" in page.text
        elif path.endswith("minute30"):
            assert tree.xpath('//a[@href="/system/jobs/#minute30-sync"]')
            assert "不按校验条件下载" in page.text and "do-update" not in page.text


def test_daily_verification_uses_exact_interval_and_unique_codes(client, monkeypatch):
    check = Mock(return_value=dict(assets=2, missing=0, invalid=0, examples=[]))
    monkeypatch.setattr("quantide.service.data_verification.verify_daily_history", check)
    fields = {
        "assets": "600000.sh，000001.sz 600000.SH",
        "start_date": "2024-02-02",
        "end_date": "2024-02-05",
    }
    result = client.post("/data/market/do-verify", data=fields)
    assert "所选范围未发现缺口或异常" in result.text
    check.assert_called_once_with(
        dt.date(2024, 2, 2), dt.date(2024, 2, 5), ["600000.SH", "000001.SZ"]
    )
    bad = client.post("/data/market/do-verify", data={**fields, "end_date": "2024-01-01"})
    assert "开始日期不能晚于结束日期" in bad.text and check.call_count == 1


def test_runtime_status_shares_one_column_and_does_not_claim_coverage(client, monkeypatch):
    from lxml import html

    items = {
        "daily_bars": "2008-04-01 至 2026-12-11",
        "stock_list": "共 100 只证券",
        "calendar": "已加载",
    }
    monkeypatch.setattr(
        "quantide.web.pages.system.runtime_monitor.data_status",
        lambda: {key: {"status": "ok", "message": value} for key, value in items.items()},
    )
    page = html.fromstring(client.get("/system/runtime-monitor/").text)
    rows = page.xpath('//table[@aria-label="数据状态"]/tbody/tr')
    assert len(rows) == 3
    for row, message in zip(rows, items.values(), strict=True):
        assert row.xpath('normalize-space(th[@scope="row"])')
        assert row.xpath("normalize-space(td[1])") == "已加载"
        assert row.xpath("normalize-space(td[2])") == message
