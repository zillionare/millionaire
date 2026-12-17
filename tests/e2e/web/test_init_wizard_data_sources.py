"""Configure first, conditionally offer demo data, then explicitly start history import."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from bs4 import BeautifulSoup

from quantide.config.realtime_source import configure_realtime_source, realtime_source
from quantide.config.tencent_trial import trial_status
from quantide.service.init_wizard import init_wizard
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.web.test_init_wizard_flow import _advance_to_runtime_step, _next_step
from tests.init_access_support import AccessClient

pytestmark = [pytest.mark.e2e, pytest.mark.release_gate]

REPO_ROOT = Path(__file__).resolve().parents[3]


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
        assert "覆盖全部 A 股和主要指数，约每 30 秒刷新一轮，仅在交易时段运行" in response.text
        assert "首次启用后 30 天内可用，到期后需要自己接入行情。" in response.text
        assert "启用内置演示行情（覆盖全部 A 股和主要指数，约每 30 秒刷新一轮，首次启用 30 天后自动关闭）" in response.text
        assert "勾选不代表取得腾讯或交易所的数据授权。到期后需要自己接入行情。" in response.text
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
        assert "启用内置演示行情" in response.text

        response = _next_step(session.client, 7, 6, realtime_choice="tencent")
        assert response.status_code == 200
        assert _step(response) == "7"
        assert realtime_source() == "tencent"
        assert trial_status().enabled


def test_provider_registry_corruption_is_reported_on_the_source_step():
    """AC-6009: the wizard's data-source step must *show* the corrupt registry.

    The wizard only reads ``providers/registry.json``; a structurally corrupt
    file must render the same ``provider_registry_corrupt`` diagnostic the
    readiness gate and data-source page use, with a user-actionable remedy,
    while the file stays byte-identical and the raw JSON is never echoed.
    """
    with init_wizard_e2e_session() as session:
        registry = session.app_config_dir / "providers" / "registry.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        raw = '{"enabled": []}'
        registry.write_text(raw, encoding="utf-8")
        before = registry.read_bytes()

        _advance_to_runtime_step(session.client, session.market_home)

        entered = session.client.get("/init-wizard/step/5")
        assert entered.status_code == 200
        _assert_registry_diagnostic(entered.text)

        nexted = _next_step(session.client, 5, 4)
        assert nexted.status_code == 200
        _assert_registry_diagnostic(nexted.text)

        switched = session.client.post(
            "/init-wizard/update-data-source",
            data={"_current_step": "5", "data_source": "baostock"},
        )
        assert switched.status_code == 200
        _assert_registry_diagnostic(switched.text)
        assert "BaoStock" in switched.text

        assert registry.read_bytes() == before
        for body in (entered.text, nexted.text, switched.text):
            assert raw not in body
            assert str(registry) not in body


def test_healthy_provider_registry_shows_no_diagnostic_on_the_source_step():
    """AC-6009: a missing or valid registry must not raise a false alarm."""
    with init_wizard_e2e_session() as session:
        _advance_to_runtime_step(session.client, session.market_home)
        response = _next_step(session.client, 5, 4)
        assert response.status_code == 200
        assert "data-provider-registry-error" not in response.text

        registry = session.app_config_dir / "providers" / "registry.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            '{"providers": {}, "enabled": {}, "enable_history": []}', encoding="utf-8"
        )
        healthy = registry.read_bytes()

        switched = session.client.post(
            "/init-wizard/update-data-source",
            data={"_current_step": "5", "data_source": "baostock"},
        )
        assert switched.status_code == 200
        assert "data-provider-registry-error" not in switched.text
        assert registry.read_bytes() == healthy


def _assert_registry_diagnostic(body: str) -> None:
    soup = BeautifulSoup(body, "html.parser")
    alert = soup.select_one('[data-provider-registry-error="provider_registry_corrupt"]')
    assert alert is not None, body
    assert alert.get("role") == "alert"
    text = alert.get_text(" ", strip=True)
    assert "provider_registry_corrupt" in text
    assert "registry.json" in text
    assert "检查、修复或重置" in text


_SERVE_SCRIPT = """
import sys

sys.path.insert(0, sys.argv[3])

import uvicorn

from quantide.app_factory import create_app

uvicorn.run(
    create_app(app_config_dir=sys.argv[1], enforce_single_instance=False),
    host="127.0.0.1",
    port=int(sys.argv[2]),
    log_level="error",
)
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for_health(base: str, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        assert process.poll() is None, "server exited during startup"
        try:
            httpx.get(base + "/api/health", timeout=1.0)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise AssertionError("server did not answer /api/health")


@pytest.mark.timeout(240)
def test_provider_registry_corruption_is_reported_by_a_real_server_process(tmp_path):
    """AC-6009: a real out-of-checkout profile and a real server process.

    The in-process client shares the interpreter with the test; this drives the
    same wizard routes over TCP against ``{"enabled": []}`` written before boot,
    so the diagnostic cannot come from a patched loader.
    """
    from quantide.migrations import initialize_v1_profile

    config_home = tmp_path / "config-home"
    market_home = tmp_path / "market-data"
    config_home.mkdir(parents=True, exist_ok=True)
    market_home.mkdir(parents=True, exist_ok=True)
    initialize_v1_profile(config_home, data_home=market_home)
    registry = config_home / "providers" / "registry.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    raw = '{"enabled": []}'
    registry.write_text(raw, encoding="utf-8")
    before = registry.read_bytes()

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "QUANTIDE_CONFIG_HOME": str(config_home),
        "QUANTIDE_DATA_HOME": str(market_home),
        "QUANTIDE_LOG_HOME": str(tmp_path / "logs"),
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _SERVE_SCRIPT, str(config_home), str(port), str(REPO_ROOT)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:
        _wait_for_health(base, process)
        with httpx.Client(base_url=base, timeout=60.0, trust_env=False) as client:
            entered = client.get("/init-wizard/step/5")
            assert entered.status_code == 200
            _assert_registry_diagnostic(entered.text)

            switched = client.post(
                "/init-wizard/update-data-source",
                data={"_current_step": "5", "data_source": "baostock"},
            )
            assert switched.status_code == 200
            _assert_registry_diagnostic(switched.text)
            assert "BaoStock" in switched.text

            for body in (entered.text, switched.text):
                assert raw not in body
                assert str(registry) not in body
    finally:
        process.kill()
        process.wait(timeout=30)

    assert registry.read_bytes() == before
