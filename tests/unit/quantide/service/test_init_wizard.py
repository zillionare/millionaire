import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import quantide.service.init_wizard as init_wizard_module
from quantide.config.paths import DEFAULT_DATA_HOME
from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP, WIZARD_TOTAL_STEPS
from quantide.data.models.app_state import AppState
from quantide.service.init_wizard import InitWizardService


@pytest.fixture(autouse=True)
def reset_service_state(db):
    db["app_state"].delete_where("1=1")
    service = InitWizardService()
    service._state = None
    yield
    db["app_state"].delete_where("1=1")
    service._state = None


def test_get_state_loads_defaults_from_config(db, monkeypatch):
    fake_settings = SimpleNamespace(
        app_home=str(Path("~/quantide-home").expanduser()),
        app_host="127.0.0.1",
        app_port=9100,
        app_prefix="/quantide",
        gateway_enabled=True,
        gateway_base_url="http://127.0.0.1:8000",
        gateway_api_key="demo-key",
        gateway_username="gateway-user",
        gateway_password="gateway-pass",
        gateway_timeout=15,
        gateway_scheme="http",
        gateway_server="127.0.0.1",
        gateway_port=8000,
        livequote_mode="gateway",
        runtime_mode="live",
        runtime_broker_adapter="demo-broker",
        data_source="tushare",
        epoch=datetime.date(2015, 1, 1),
    )
    monkeypatch.setattr(init_wizard_module, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(init_wizard_module, "get_dingtalk_access_token", lambda: "dt-token")
    monkeypatch.setattr(init_wizard_module, "get_dingtalk_secret", lambda: "dt-secret")
    monkeypatch.setattr(init_wizard_module, "get_dingtalk_keyword", lambda: "dt-keyword")
    monkeypatch.setattr(init_wizard_module, "get_mail_receivers", lambda: ["to@example.com"])
    monkeypatch.setattr(init_wizard_module, "get_mail_sender", lambda: "from@example.com")
    monkeypatch.setattr(init_wizard_module, "get_mail_server", lambda: "smtp.example.com")
    monkeypatch.setattr(init_wizard_module, "get_tushare_token", lambda: "ts-cfg-token")

    service = InitWizardService()
    state = service.get_state(force_refresh=True)

    assert state.app_home == str(Path("~/quantide-home").expanduser())
    assert state.app_host == "127.0.0.1"
    assert state.app_port == 9100
    assert state.app_prefix == "/quantide"
    assert state.gateway_base_url == "/"
    assert state.gateway_enabled is True
    assert state.gateway_api_key == "demo-key"
    assert state.gateway_username == "gateway-user"
    assert state.gateway_password == "gateway-pass"
    assert state.gateway_timeout == 15
    assert state.livequote_mode == "gateway"
    assert state.runtime_mode == "live"
    assert state.runtime_broker_adapter == "demo-broker"
    assert state.data_source == "tushare"
    assert state.tushare_token == "ts-cfg-token"
    assert state.epoch == datetime.date(2015, 1, 1)
    assert state.history_start_date >= datetime.date(2015, 1, 1)
    assert state.notify_dingtalk_access_token == "dt-token"
    assert state.notify_mail_to == "to@example.com"


def test_get_state_defaults_to_localhost_bind(db):
    service = InitWizardService()
    state = service.get_state(force_refresh=True)

    assert state.app_host == "127.0.0.1"


def test_feature_status_and_redirect_follow_gateway_state(db, monkeypatch):
    monkeypatch.setattr(init_wizard_module, "supports_live_trading", lambda: True)
    service = InitWizardService()

    state = AppState(
        init_completed=True,
        init_step=WIZARD_FINAL_STEP,
        app_home="/tmp/market-home",
        tushare_token="ts-token",
        gateway_enabled=False,
        gateway_base_url="",
    )
    service.save_state(state)

    status = service.get_feature_status()
    assert status["backtest"] is True
    assert status["simulation"] is True
    assert status["live_trading"] is False
    assert service.get_completion_redirect() == "/"

    service.save_gateway_config(
        enabled=True,
        server="127.0.0.1",
        port=8000,
        prefix="/",
        api_key="k1",
    )
    service.complete_initialization()

    monkeypatch.setattr(service, "test_gateway_connection", lambda **kwargs: (True, "ok"))

    status = service.get_feature_status()
    assert status["simulation"] is True
    assert status["live_trading"] is False
    assert service.get_completion_redirect() == "/"


def test_feature_status_treats_unreachable_gateway_as_unavailable(db, monkeypatch):
    service = InitWizardService()
    service.save_state(
        AppState(
            init_completed=True,
            init_step=WIZARD_FINAL_STEP,
            app_home="/tmp/market-home",
            tushare_token="ts-token",
            gateway_enabled=True,
            gateway_server="127.0.0.1",
            gateway_port=8000,
            gateway_base_url="/",
            gateway_api_key="k1",
            gateway_timeout=3,
        )
    )

    monkeypatch.setattr(
        service,
        "test_gateway_connection",
        lambda **kwargs: (False, "unreachable"),
    )

    status = service.get_feature_status()

    assert status["backtest"] is True
    assert status["simulation"] is True
    assert status["live_trading"] is False


def test_gateway_connection_handles_invalid_url_input(db):
    service = InitWizardService()

    ok, msg = service.test_gateway_connection(server="", port=8000, prefix="/")
    assert ok is False
    assert "server" in msg

    assert service._normalize_gateway_url("127.0.0.1:8000") == "http://127.0.0.1:8000"


def test_save_gateway_config_uses_slash_default_and_redirect_by_server(db):
    service = InitWizardService()
    service.save_state(
        AppState(
            init_completed=True,
            init_step=WIZARD_FINAL_STEP,
            app_home="/tmp/market-home",
            gateway_enabled=False,
            gateway_base_url="/",
        )
    )

    service.save_gateway_config(
        enabled=True,
        server="127.0.0.1",
        port=8000,
        prefix="/",
        api_key="k1",
    )
    service.complete_initialization()

    state = service.get_state(force_refresh=True)
    assert state.gateway_base_url == "/"
    assert service.get_completion_redirect() == "/"


def test_start_initialization_resets_step_but_preserves_saved_values(db):
    service = InitWizardService()
    service.save_state(
        AppState(
            init_completed=True,
            init_step=5,
            app_home="/persisted/home",
            gateway_server="persisted-host",
            gateway_port=9000,
            gateway_base_url="/gateway",
            gateway_api_key="persisted-key",
            tushare_token="ts-token",
        )
    )

    state = service.start_initialization(reset_step=True)

    assert state.init_step == 1
    assert state.app_home == "/persisted/home"
    assert state.gateway_server == "persisted-host"
    assert state.gateway_api_key == "persisted-key"
    assert state.tushare_token == "ts-token"


def test_save_gateway_config_requires_api_key_when_enabled(db):
    service = InitWizardService()

    with pytest.raises(ValueError, match="访问密钥"):
        service.save_gateway_config(
            enabled=True,
            server="127.0.0.1",
            port=8000,
            prefix="/",
            api_key="   ",
        )


def test_save_admin_password_updates_existing_admin(db, monkeypatch):
    class FakeRepo:
        def __init__(self):
            self.updated = None

        def get_by_username(self, username):
            assert username == "admin"
            return SimpleNamespace(id=7, username="admin")

        def update(self, user_id, **kwargs):
            self.updated = (user_id, kwargs)
            return True

    fake_auth = SimpleNamespace(user_repo=FakeRepo())
    monkeypatch.setattr(
        init_wizard_module.AuthManager, "get_instance", staticmethod(lambda: fake_auth)
    )

    service = InitWizardService()
    service.save_admin_password("new-secret")

    assert fake_auth.user_repo.updated == (7, {"password": "new-secret"})


def test_get_progress_uses_new_step_labels(db):
    service = InitWizardService()
    service.save_state(AppState(init_step=3))

    progress = service.get_progress()
    names = [step["name"] for step in progress["steps"]]

    assert names == [
        "欢迎",
        "运行环境",
        "管理员密码",
        "配置 AI 助手",
        "配置数据源",
        "配置实时行情",
        "数据准备与完成",
    ]
    assert progress["total_steps"] == WIZARD_TOTAL_STEPS


def test_complete_initialization_uses_shared_final_step(db):
    service = InitWizardService()
    service.save_state(AppState(app_home="/tmp/market-home", init_step=5))

    service.complete_initialization()

    state = service.get_state(force_refresh=True)
    assert state.init_completed is True
    assert state.init_step == WIZARD_FINAL_STEP


def test_save_runtime_config_keeps_auth_on_fixed_config_db(db, monkeypatch, tmp_path):
    rebound: dict[str, str] = {}
    fake_auth = SimpleNamespace(
        auth_db=SimpleNamespace(db_path="/tmp/old.db"),
        rebind_database=lambda path: rebound.setdefault("db_path", path),
    )

    monkeypatch.setattr(
        init_wizard_module.AuthManager,
        "get_instance",
        staticmethod(lambda: fake_auth),
    )
    monkeypatch.setattr(
        init_wizard_module,
        "get_app_db_path",
        lambda: tmp_path / "config" / "quantide.db",
    )

    service = InitWizardService()
    service.save_runtime_config(
        home=str(tmp_path / "market-home"),
        host="127.0.0.1",
        port=8130,
        prefix="/",
    )

    assert rebound["db_path"] == str((tmp_path / "config" / "quantide.db").resolve())


def test_save_runtime_config_defaults_blank_home_and_expands_user(db, monkeypatch):
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)
    service = InitWizardService()

    service.save_runtime_config(
        home="   ",
        host="127.0.0.1",
        port=8130,
        prefix="/",
    )

    state = service.get_state(force_refresh=True)
    assert state.app_home == str(Path(DEFAULT_DATA_HOME).expanduser())


def test_save_data_init_config_requires_tushare_token(db):
    service = InitWizardService()

    with pytest.raises(ValueError, match="Tushare Token"):
        service.save_data_init_config(
            epoch=datetime.date(2024, 1, 1),
            data_source="tushare",
            tushare_token="   ",
            history_years=3,
        )


def test_save_data_init_config_rejects_unknown_data_source(db):
    service = InitWizardService()

    with pytest.raises(ValueError, match="不支持的数据源"):
        service.save_data_init_config(
            epoch=datetime.date(2024, 1, 1),
            data_source="unknown",
            tushare_token="token",
            history_years=3,
        )


class TestTestGatewayConnectionAgainstDevStub:
    """针对 ``InitWizardService.test_gateway_connection`` 的回归测试 (issue #28).

    之前的实现直接访问 ``/ping``，真实 qmt-gateway 不暴露该路径，
    而所有 ``/api/...`` 端点又要求 ``X-API-Key`` 请求头，因此
    ``GET /ping`` 在生产环境恒为 404。这条调用链是布局层
    ``get_feature_status`` 在每次渲染时都会跑的探测，正是它把
    「实盘」/「仿真」菜单锁住的原因。这里验证修复后的契约：
    走 ``/api/ping``，带 ``X-API-Key`` 头；错 key / 无 key 给出
    明确的鉴权错误；空 server 仍然安全短路。
    """

    def _service(self) -> InitWizardService:
        return InitWizardService()

    def test_returns_success_when_api_key_matches(self) -> None:
        from urllib.parse import urlparse

        from tests.e2e.support.gateway_stub import running_gateway_stub

        with running_gateway_stub(prefix="/qmt", api_key="good-key") as stub:
            host = urlparse(stub.base_url).hostname
            port = urlparse(stub.base_url).port
            ok, msg = self._service().test_gateway_connection(
                server=host, port=port, prefix="/qmt", api_key="good-key"
            )
        assert ok is True
        assert "通过" in msg

    def test_returns_auth_error_when_api_key_missing(self) -> None:
        from urllib.parse import urlparse

        from tests.e2e.support.gateway_stub import running_gateway_stub

        with running_gateway_stub(prefix="/qmt", api_key="good-key") as stub:
            host = urlparse(stub.base_url).hostname
            port = urlparse(stub.base_url).port
            ok, msg = self._service().test_gateway_connection(
                server=host, port=port, prefix="/qmt", api_key=""
            )
        assert ok is False
        assert "鉴权" in msg

    def test_returns_auth_error_when_api_key_wrong(self) -> None:
        from urllib.parse import urlparse

        from tests.e2e.support.gateway_stub import running_gateway_stub

        with running_gateway_stub(prefix="/qmt", api_key="good-key") as stub:
            host = urlparse(stub.base_url).hostname
            port = urlparse(stub.base_url).port
            ok, msg = self._service().test_gateway_connection(
                server=host, port=port, prefix="/qmt", api_key="bad-key"
            )
        assert ok is False
        assert "鉴权" in msg

    def test_rejects_blank_server_without_network_call(self) -> None:
        ok, msg = self._service().test_gateway_connection(
            server="", port=8130, prefix="/", api_key="x"
        )
        assert ok is False
        assert "server" in msg


class TestFeatureStatusWithRealReachableGateway:
    """端到端验证 issue #28：保存网关配置后, 菜单应可用.

    不打 monkeypatch，让 ``test_gateway_connection`` 走真实端点
    （dev stub 上的 ``/qmt/api/ping``），确保 fix 之后
    ``get_feature_status()`` 不再因 404 误判为「网关不可用」。
    """

    def test_live_trading_flips_true_when_gateway_reachable(self, monkeypatch) -> None:
        from urllib.parse import urlparse

        from tests.e2e.support.gateway_stub import running_gateway_stub

        monkeypatch.setattr(init_wizard_module, "supports_live_trading", lambda: True)
        monkeypatch.setattr("quantide.data.models.app_state.supports_live_trading", lambda: True)
        service = InitWizardService()
        service.save_state(
            AppState(
                init_completed=True,
                init_step=WIZARD_FINAL_STEP,
                app_home="/tmp/market-home",
                tushare_token="ts-token",
                gateway_enabled=True,
                gateway_base_url="/qmt",
                gateway_api_key="good-key",
                gateway_server="127.0.0.1",
                gateway_port=0,  # filled in below
                gateway_timeout=3,
            )
        )

        with running_gateway_stub(prefix="/qmt", api_key="good-key") as stub:
            parsed = urlparse(stub.base_url)
            state = service.get_state()
            state.gateway_server = parsed.hostname or "127.0.0.1"
            state.gateway_port = int(parsed.port or 80)
            service.save_state(state)

            status = service.get_feature_status()

        assert status["backtest"] is True
        assert status["simulation"] is True
        assert status["live_trading"] is True


def test_save_runtime_config_persists_workspace_directories(db, monkeypatch, tmp_path):
    monkeypatch.setattr(
        init_wizard_module.AuthManager,
        "get_instance",
        staticmethod(lambda: None),
    )
    service = InitWizardService()
    factor_dir = tmp_path / "factors"
    strategy_dir = tmp_path / "strategies"

    service.save_runtime_config(
        home=str(tmp_path / "market"),
        host="127.0.0.1",
        port=8130,
        prefix="/",
        factor_dir=str(factor_dir),
        strategy_dir=str(strategy_dir),
    )

    state = service.get_state(force_refresh=True)
    assert state.factor_dir == str(factor_dir.resolve())
    assert state.strategy_dir == str(strategy_dir.resolve())
    assert factor_dir.is_dir()
    assert strategy_dir.is_dir()


def test_baostock_source_is_token_free_and_keeps_backtest_available(db):
    service = InitWizardService()
    service.save_data_init_config(
        epoch=datetime.date(2024, 1, 1),
        tushare_token="",
        history_years=2,
        data_source="baostock",
    )
    state = service.get_state(force_refresh=True)
    assert state.data_source == "baostock"
    assert state.tushare_token == ""
    assert state.data_source_mode == "standard"
    state.init_completed = True
    state.init_step = WIZARD_FINAL_STEP
    state.app_home = "/tmp/baostock-market"
    service.save_state(state)
    assert service.get_feature_status()["backtest"] is True
    assert state.can_use_backtest() is True


def test_demo_mode_allows_backtest_without_any_token(db):
    service = InitWizardService()
    state = AppState(
        init_completed=True,
        init_step=WIZARD_FINAL_STEP,
        app_home="/tmp/formal-market",
        data_source_mode="demo_bundle",
        demo_home="/tmp/demo-market",
        tushare_token="",
    )
    service.save_state(state)
    assert state.is_demo_mode
    assert state.can_use_backtest() is True
    assert service.get_feature_status()["backtest"] is True
