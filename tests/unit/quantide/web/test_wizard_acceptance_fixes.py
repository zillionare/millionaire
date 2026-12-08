"""Unit tests for v0.6 acceptance batch-1 wizard and datasource fixes."""

from __future__ import annotations

from fasthtml.common import to_xml
from starlette.testclient import TestClient

from quantide.web.components.data_source_comparison import (
    data_source_comparison_modal,
    load_comparison_markdown,
)
from quantide.web.pages.init_wizard import init_wizard_app
from quantide.web.pages.system.datasource import _build_config_card
from quantide.web.pages.wizard_step_views import Step5_DataSetup


def test_wizard_page_sets_millionaire_title_not_fasthtml_default(monkeypatch):
    from quantide.data.models.app_state import AppState
    from quantide.web.pages import init_wizard as wizard_mod

    state = AppState()
    monkeypatch.setattr(wizard_mod.init_wizard, "is_initialized", lambda: False)
    monkeypatch.setattr(wizard_mod.init_wizard, "get_state", lambda force_refresh=False: state)
    monkeypatch.setattr(wizard_mod.init_wizard, "start_initialization", lambda reset_step=True: None)
    monkeypatch.setattr(wizard_mod, "load_access_report", lambda st: None)

    client = TestClient(init_wizard_app)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 200
    assert "<title>Millionaire - 匡醍量化</title>" in resp.text
    assert "FastHTML page" not in resp.text


def test_step5_layout_optional_tushare_link_comparison_and_friendly_baostock_hint():
    html = str(Step5_DataSetup({"tushare_token": "", "history_years": 1, "epoch": "2005-01-01"}))
    assert "https://tushare.pro" in html
    assert "数据源差异" in html
    assert "/init-wizard/data-source-comparison" in html
    assert (
        "30分钟线由 BaoStock 提供，在请求时可能受限额影响，建议保持默认以便快速演示；后续可在系统设置中打开"
        in html
    )
    assert "本地观测" not in html
    assert "高级设置" in html
    assert 'value="1"' in html


def test_comparison_document_is_updatable_and_served_in_wizard_and_system():
    md = load_comparison_markdown()
    assert "历史涨跌停" in md
    assert "BaoStock" in md
    assert "Tushare Pro" in md

    modal_html = to_xml(data_source_comparison_modal())
    assert "历史涨跌停" in modal_html
    assert "https://tushare.pro" in modal_html

    client = TestClient(init_wizard_app)
    resp = client.get("/data-source-comparison")
    assert resp.status_code == 200
    assert "数据源差异说明" in resp.text
    assert "历史涨跌停" in resp.text


def test_system_datasource_card_exposes_comparison_doc_and_minute30_sync_all():
    html = str(
        _build_config_card(
            {
                "data_source": "baostock",
                "tushare_token": "",
                "epoch": "2005-01-01",
                "history_years": 1,
                "minute30_mode": "example_pool",
            }
        )
    )
    assert "/system/datasource/comparison" in html
    assert "数据源差异" in html
    assert "/system/datasource/sync-minute30-all" in html
    assert "立即后台补齐全部沪深 30 分钟线" in html
    assert 'name="minute30_mode"' in html


def test_sync_progress_dialog_hides_baostock_usage_when_tushare_serves_all(monkeypatch):
    from quantide.web.pages.wizard_layout import SyncProgressDialog
    from quantide.web.pages.wizard_sync import minute30_status_payload

    monkeypatch.setattr("quantide.service.baostock_usage.active_sync_uses_baostock", lambda *a, **kw: False)
    monkeypatch.setattr("quantide.service.baostock_usage.active_minute_uses_baostock", lambda: False)

    html = SyncProgressDialog().__html__()
    assert 'id="sync-usage"' in html
    assert "本地观测" not in html
    assert "BaoStock 未提供公开额度接口" not in html
    assert minute30_status_payload()["usage"] == ""


def test_step5_hides_baostock_hint_when_tushare_has_verified_minute_permission(monkeypatch):
    monkeypatch.setattr(
        "quantide.service.data_source_access.cached_tushare_minute_permission",
        lambda token: token == "paid-token",
    )
    html = str(Step5_DataSetup({"tushare_token": "paid-token", "history_years": 1}))
    assert "30分钟线由 BaoStock 提供" not in html
    assert "的日线历史数据。" in html
    assert "30 分钟线默认下载" not in html


def test_published_history_end_respects_daily_bars_sync_schedule(monkeypatch):
    import datetime

    from quantide.service import maintenance

    monkeypatch.setattr(maintenance.calendar, "is_trade_day", lambda d: True)
    monkeypatch.setattr(
        maintenance.calendar,
        "day_shift",
        lambda d, offset: d + datetime.timedelta(days=offset),
    )

    before_cutoff = datetime.datetime(2026, 12, 8, 15, 47)
    after_cutoff = datetime.datetime(2026, 12, 8, 17, 40)

    assert maintenance.daily_sync_ready_time() == datetime.time(17, 35)
    assert maintenance.published_history_end(
        datetime.date(2026, 12, 8), now=before_cutoff
    ) == datetime.date(2026, 12, 7)
    assert maintenance.published_history_end(
        datetime.date(2026, 12, 8), now=after_cutoff
    ) == datetime.date(2026, 12, 8)


def test_backtest_date_defaults_align_to_local_daily_bars_and_error_links_to_market(monkeypatch):
    import datetime
    from types import SimpleNamespace

    from quantide.data.datasets.readiness import DatasetNotReady
    from quantide.service.data_coverage import default_backtest_date_window
    from quantide.web.pages.strategy import _backtest_error_modal
    from quantide.web.pages.strategy_backtest_views import _base_backtest_fields

    fake_daily = SimpleNamespace(
        _initialized=True,
        start=datetime.date(2025, 12, 8),
        end=datetime.date(2026, 12, 7),
    )
    monkeypatch.setattr("quantide.data.models.daily_bars.daily_bars", fake_daily)

    start_iso, end_iso, local_range = default_backtest_date_window("1d")
    assert (start_iso, end_iso) == ("2025-12-08", "2026-12-07")
    assert local_range == ("2025-12-08", "2026-12-07")

    fields_html = "".join(to_xml(node) for node in _base_backtest_fields("1d", {}))
    assert 'value="2025-12-08"' in fields_html
    assert 'value="2026-12-07"' in fields_html
    assert "/data/market?tab=update" in fields_html

    modal_html = to_xml(
        _backtest_error_modal(
            DatasetNotReady("所需数据集未就绪：missing_window:bars:1d[SZ]"),
            {"start_date": "2024-01-01", "end_date": "2026-12-08", "interval": "1d"},
        )
    )
    assert "超出本地已有数据范围" in modal_html
    assert "2025-12-08 ～ 2026-12-07" in modal_html
    assert "/data/market?tab=update&amp;start_date=2024-01-01&amp;end_date=2026-12-08" in modal_html
    assert "missing_window:bars:1d[SZ]" in modal_html


def test_run_backtest_prompts_to_adjust_to_local_range_and_runs_when_confirmed(monkeypatch):
    import asyncio
    import datetime
    from types import SimpleNamespace

    from quantide.web.pages import strategy as strategy_page

    fake_daily = SimpleNamespace(
        _initialized=True,
        start=datetime.date(2025, 12, 8),
        end=datetime.date(2026, 12, 7),
    )
    monkeypatch.setattr("quantide.data.models.daily_bars.daily_bars", fake_daily)
    monkeypatch.setattr(
        "quantide.data.models.calendar.calendar.ceiling", lambda d, _ft: d
    )
    monkeypatch.setattr(
        "quantide.data.models.calendar.calendar.floor", lambda d, _ft: d
    )

    started: list[dict[str, object]] = []

    def _fake_start(name, form):
        started.append({"name": name, "start": form["start_date"], "end": form["end_date"]})
        return "bt-ok-123"

    monkeypatch.setattr(strategy_page, "_start_backtest_from_form", _fake_start)

    class _FakeReq:
        def __init__(self, data):
            self._data = data

        async def form(self):
            return self._data

    out_of_range = {
        "start_date": "2024-01-01",
        "end_date": "2026-12-08",
        "initial_cash": "500000",
        "interval": "1d",
        "param_fast": "5",
    }
    resp = asyncio.run(strategy_page.run_backtest(_FakeReq(out_of_range), name="dual_ma"))
    html = to_xml(resp)
    assert started == []
    assert 'id="backtest-range-confirm-modal"' in html
    assert "按本地范围回测（2025-12-08 ～ 2026-12-07）" in html
    assert 'hx-post="/strategy/dual_ma/backtest/run"' in html
    assert 'name="start_date" value="2025-12-08"' in html
    assert 'name="end_date" value="2026-12-07"' in html
    assert 'name="param_fast" value="5"' in html

    # Confirming with adjusted dates immediately launches the backtest
    adjusted = {**out_of_range, "start_date": "2025-12-08", "end_date": "2026-12-07"}
    confirmed = asyncio.run(strategy_page.run_backtest(_FakeReq(adjusted), name="dual_ma"))
    assert confirmed.headers.get("HX-Redirect") == "/strategy/backtest/bt-ok-123"
    assert started == [{"name": "dual_ma", "start": "2025-12-08", "end": "2026-12-07"}]
