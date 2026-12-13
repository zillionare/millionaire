"""影子运行对照页基础渲染测试。"""

from __future__ import annotations

from tests.e2e.support.system_settings_session import system_settings_e2e_session


def test_tracking_page_renders_empty_state():
    with system_settings_e2e_session() as session:
        response = session.client.get("/tracking/unknown-account")
        fragment = session.client.get("/tracking/unknown-account", headers={"HX-Request": "true"})
        signals = session.client.get("/tracking/unknown-account?view=signals")
    for page in (response, fragment, signals):
        assert "查看只读示例" not in page.text and "demo=1" not in page.text
    assert response.status_code == 200
    assert response.text.count("<head>") == 1
    assert "/static/vendor/franken-ui-2.0.0-core.min.css" in response.text
    assert "/static/vendor/htmx-1.9.12.min.js" in response.text
    assert fragment.status_code == 200 and "<head>" not in fragment.text
    assert "影子运行对照" in response.text
    assert "暂无跟踪数据" in response.text
    assert "净值对照" in response.text and "信号对照" in response.text
    assert 'data-tracking-view="nav"' in response.text
    assert "shadow-signals" not in response.text
    assert signals.status_code == 200
    assert 'data-tracking-view="signals"' in signals.text
    assert 'id="shadow-signals"' in signals.text
    assert 'id="shadow-signals"' not in fragment.text


def test_tracking_demo_is_read_only_and_navigable(tmp_path, monkeypatch):
    from starlette.requests import Request

    import quantide.web.pages.tracking as module
    from quantide.service.strategy_tracking import TrackingStore

    store = TrackingStore(tmp_path / "demo-track.db")

    class _ForbiddenStore:
        path = store.path

        def __getattr__(self, name):
            raise AssertionError(f"demo touched tracking_store.{name}")

    monkeypatch.setattr(module, "tracking_store", _ForbiddenStore())

    def req(path: str) -> Request:
        query = path.split("?", 1)[1] if "?" in path else ""
        return Request(
            {
                "type": "http",
                "path": path.split("?", 1)[0],
                "query_string": query.encode(),
                "headers": [],
                "path_params": {"portfolio_id": "paper-example"},
            }
        )

    before = store.path.stat().st_mtime_ns
    nav = module.tracking_page(req("/tracking/paper-example?demo=1")).body.decode()
    signals = module.tracking_page(req("/tracking/paper-example?demo=1&view=signals")).body.decode()

    assert "只读示例" in nav and "不代表真实账户" in nav
    assert "2026-11-20" in nav and "1,023,560.00" in nav
    assert "?demo=1" in nav and "退出示例" in nav
    assert "view=signals" in nav and "demo=1" in nav
    assert "shadow-signals" not in nav
    assert 'data-tracking-view="signals"' in signals
    assert "600519.SH" in signals and "300750.SZ" in signals
    assert signals.count("交易日：2026-11-20") == 1
    assert "闭合槽" not in signals and "数据截止" not in signals
    assert ">14:57:03<" in signals and ">15:04:11<" in signals
    assert ">板块<" not in signals and ">目标<" not in signals
    assert "+0.842<" in signals and "计划持有：第 1、2 名" in signals
    assert "?demo=1" in signals
    assert 'href="/tracking/paper-example?view=signals"' in signals
    assert 'href="/tracking/paper-example"' in nav
    assert "/toggle" not in nav + signals
    assert store.path.stat().st_mtime_ns == before


def test_tracking_page_renders_30m_bars_and_gaps(tmp_path, monkeypatch):
    import datetime

    from starlette.requests import Request

    import quantide.web.pages.tracking as module
    from quantide.service.strategy_tracking import TrackingStore

    store = TrackingStore(tmp_path / "page-track.db")
    store.ensure_run(
        "paper:p1",
        "p1",
        start_date=datetime.date(2026, 10, 27),
        fill_timing="next_open",
        bar_interval="30m",
    )
    store.update_run("paper:p1", gap_slots=["2026-10-27T10:30:00+08:00"])
    store.save_bar(
        runtime_id="paper:p1",
        portfolio_id="p1",
        bar_slot="2026-10-27T10:00:00+08:00",
        bar_interval="30m",
        source="dry_run",
        nav=100100.0,
        cash=90000.0,
        market_value=10100.0,
        positions=[{"asset": "000001.SZ", "shares": 1000, "avail": 1000}],
    )
    store.save_bar(
        runtime_id="paper:p1",
        portfolio_id="p1",
        bar_slot="2026-10-27T10:00:00+08:00",
        bar_interval="30m",
        source="actual",
        nav=99950.0,
        cash=90000.0,
        market_value=9950.0,
        positions=[{"asset": "000001.SZ", "shares": 900, "avail": 900}],
    )
    store.save_bar(
        runtime_id="paper:p1",
        portfolio_id="p1",
        bar_slot="2026-10-27T10:30:00+08:00",
        bar_interval="30m",
        source="dry_run",
        nav=100200.0,
        cash=90000.0,
        market_value=10200.0,
        positions=[{"asset": "000001.SZ", "shares": 1000, "avail": 1000}],
    )
    monkeypatch.setattr(module, "tracking_store", store)
    req = Request(
        {
            "type": "http",
            "path": "/tracking/p1",
            "query_string": b"",
            "headers": [],
            "path_params": {"portfolio_id": "p1"},
        }
    )
    response = module.tracking_page(req)
    html = response.body.decode()
    assert "逐 30m bar" in html
    assert "2026-10-27 10:00" in html
    assert "2026-10-27 10:30" in html
    assert "100,100.00" in html
    assert "99,950.00" in html
    assert "150.00" in html
    assert "000001.SZ 1000" in html
    assert "000001.SZ 900" in html
    assert "待回补缺口 1 个" in html
    assert "2026-10-27T10:30:00+08:00" in html
    assert "实际缺失 1 个" in html
    assert "实际缺失" in html.split("实际净值", 1)[-1]


def test_persisted_daily_comparison_uses_preview_tables_without_demo_links(tmp_path, monkeypatch):
    """Feed identical rows through storage and preview and compare the rendered components."""
    from lxml import html

    from quantide.service.strategy_signals import store_for
    from quantide.service.strategy_tracking import TrackingStore
    from quantide.web.pages import tracking, tracking_demo

    with system_settings_e2e_session() as session:
        store = TrackingStore(tmp_path / "accounts.db")
        monkeypatch.setattr(tracking, "tracking_store", store)
        account = dict(runtime_id="paper:sample", portfolio_id="sample")
        store.ensure_run(**account)
        for row in tracking_demo.demo_daily_rows():
            store.save_daily(
                **account,
                day=row["date"],
                nav=row["nav"],
                cash=row["nav"],
                market_value=0,
                positions=[],
                source=row["source"],
                model_hash=row["model_hash"],
            )
        for signal in tracking_demo.demo_signals():
            store_for(store.path).record(**{**signal.as_dict(), **account})
        for view, path in [("nav", "//main//table"), ("signals", '//*[@id="shadow-signals"]')]:
            url = "/tracking/sample?view=" + view
            stored = session.client.get(url).text
            preview = session.client.get(url + "&demo=1").text
            assert "查看只读示例" not in stored and "demo=1" not in stored
            actual = html.fromstring(stored).xpath(path)[0]
            sample = html.fromstring(preview).xpath(path)[0]
            assert html.tostring(actual, with_tail=False) == html.tostring(sample, with_tail=False)
