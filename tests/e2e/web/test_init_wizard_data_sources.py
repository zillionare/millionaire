"""Configure first, conditionally offer demo data, then explicitly start history import."""

from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

from quantide.config.realtime_source import configure_realtime_source, realtime_source
from quantide.config.tencent_trial import trial_status
from quantide.service.init_wizard import init_wizard
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.web.test_init_wizard_flow import _advance_to_runtime_step, _next_step
from tests.init_access_support import AccessClient

pytestmark = [pytest.mark.e2e, pytest.mark.release_gate]


def _configure(session):
    return _next_step(session.client, 6, 5, epoch="2024-01-01", data_source="tushare",
                      tushare_token="not-a-real-token", history_years="1")


def _step(response):
    return BeautifulSoup(response.text, "html.parser").select_one('[name="_current_step"]')["value"]


def test_no_realtime_account_sees_optional_demo_then_explicit_download_confirmation():
    with init_wizard_e2e_session() as session, patch(
        "quantide.web.pages.init_wizard.start_wizard_sync"
    ) as download:
        _advance_to_runtime_step(session.client, session.market_home)
        response = _configure(session)
        assert _step(response) == "6"
        assert "配置实时行情数据源" in response.text
        assert response.text.count("用于仿真与实盘交易的实时行情") == 1
        assert "MarketDataHub" not in response.text
        assert "仿真行情" not in response.text
        assert "仅能启用30天。30天之后，将自动关闭。" in response.text
        assert "启用爬虫获取实时行情（仅演示，首次启用30天自动关闭）" in response.text
        assert "勾选不代表取得腾讯或交易所的数据授权。演示结束后，请自行通过扩展接入其它行情实现。" in response.text
        assert "暂不启用，仅研究回测（仿真功能将不可用）" in response.text
        assert "自定义实时行情扩展" not in response.text
        assert not trial_status().enabled
        download.assert_not_called()
        response = _next_step(session.client, 7, 6)
        assert _step(response) == "7"
        assert "开始下载历史数据" in response.text
        assert "not-a-real-token" not in response.text
        assert realtime_source() == "none"
        assert not init_wizard.get_state().init_completed
        download.assert_not_called()


def test_supported_realtime_account_sees_preselected_tushare_without_starting_demo_clock():
    with init_wizard_e2e_session() as session, patch(
        "quantide.service.data_source_access.create_probe_client",
        return_value=AccessClient(realtime=True),
    ), patch("quantide.web.pages.init_wizard.start_wizard_sync") as download:
        _advance_to_runtime_step(session.client, session.market_home)
        response = _configure(session)
        assert _step(response) == "6"
        assert response.text.count("用于仿真与实盘交易的实时行情") == 1
        assert "您的 Tushare 账号已有实时行情权限，无须额外配置。请点击下一步继续。" in response.text
        assert 'name="realtime_choice"' not in response.text
        response = _next_step(session.client, 7, 6)
        assert _step(response) == "7"
        assert realtime_source() == "tushare"
        assert not trial_status().first_enabled_at
        download.assert_not_called()


@pytest.mark.parametrize("endpoint,label", [("stock_st", "历史 ST 标记"),
                                           ("stk_limit", "历史涨跌停价格")])
def test_critical_permissions_block_bulk_download_and_explain_account_upgrade(endpoint, label):
    with init_wizard_e2e_session() as session, patch(
        "quantide.service.data_source_access.create_probe_client",
        return_value=AccessClient(failures={endpoint: PermissionError("权限不足 secret")}),
    ), patch("quantide.web.pages.init_wizard.start_wizard_sync") as download:
        _advance_to_runtime_step(session.client, session.market_home)
        response = _configure(session)
        assert _step(response) == "5"
        assert label in response.text
        assert "权限中心" in response.text
        assert "secret" not in response.text
        response = session.client.post("/init-wizard/download")
        assert _step(response) == "5"
        download.assert_not_called()


def test_demo_requires_opt_in_and_completion_requires_successful_history_import():
    with init_wizard_e2e_session() as session:
        _advance_to_runtime_step(session.client, session.market_home)
        _configure(session)
        response = _next_step(session.client, 7, 6, realtime_choice="tencent")
        assert _step(response) == "7"
        assert "实时行情快照" not in response.text
        assert "实时分钟接口权限" not in response.text
        assert "实时快照与实时分钟是可选项" not in response.text
        assert "此检查验证所选首次下载窗口" not in response.text
        assert "将下载证券列表、交易日历、日线、复权因子、ST、涨跌停及指数历史数据。" in response.text
        assert trial_status().enabled
        assert realtime_source() == "tencent"
        response = session.client.post("/init-wizard/complete")
        assert "请先完成历史数据下载" in response.text
        assert not init_wizard.get_state().init_completed


def test_back_from_auto_selected_realtime_walks_back_one_page_at_a_time():
    with init_wizard_e2e_session() as session, patch(
        "quantide.service.data_source_access.create_probe_client",
        return_value=AccessClient(realtime=True),
    ):
        _advance_to_runtime_step(session.client, session.market_home)
        assert _step(_configure(session)) == "6"
        assert _step(_next_step(session.client, 7, 6)) == "7"
        response = session.client.post("/init-wizard/step/6",
                                       data={"nav": "prev", "_current_step": "7"})
        assert _step(response) == "6"
        assert "您的 Tushare 账号已有实时行情权限" in response.text
        response = session.client.post("/init-wizard/step/5",
                                       data={"nav": "prev", "_current_step": "6"})
        assert _step(response) == "5"
        assert "Tushare 访问密钥" in response.text


def test_incomplete_wizard_ignores_stale_tencent_and_defaults_to_none():
    with init_wizard_e2e_session() as session:
        configure_realtime_source("tencent")
        _advance_to_runtime_step(session.client, session.market_home)
        assert realtime_source() == "none"

        configure_realtime_source("tencent")
        response = _configure(session)
        assert _step(response) == "6"
        soup = BeautifulSoup(response.text, "html.parser")
        checked = soup.select_one('input[name="realtime_choice"][checked]')
        assert checked is not None
        assert checked["value"] == "none"
        assert "暂不启用，仅研究回测（仿真功能将不可用）" in response.text


def test_damaged_realtime_choice_does_not_make_next_silently_do_nothing():
    """A damaged saved choice must surface, not answer "下一步" with a 500.

    htmx does not swap non-2xx responses, so a server error here looks exactly
    like a click that did nothing.  The step must render and let the user pick
    a source that repairs the file.
    """
    from quantide.config.paths import ensure_app_config_dir

    with init_wizard_e2e_session() as session:
        _advance_to_runtime_step(session.client, session.market_home)
        assert _step(_configure(session)) == "6"

        path = ensure_app_config_dir() / "realtime-source.json"
        path.write_text("{oops", encoding="utf-8")

        # Re-rendering the step (上一步 then 下一步) must also survive.
        response = _next_step(session.client, 6, 5, epoch="2024-01-01",
                              data_source="tushare", tushare_token="not-a-real-token",
                              history_years="1")
        assert response.status_code == 200
        assert _step(response) == "6"
        assert "启用爬虫获取实时行情" in response.text

        response = _next_step(session.client, 7, 6, realtime_choice="tencent")
        assert response.status_code == 200
        assert _step(response) == "7"
        assert realtime_source() == "tencent"
        assert trial_status().enabled
