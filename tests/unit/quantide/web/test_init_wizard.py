import asyncio
import datetime
from types import SimpleNamespace

import pytest

from quantide.config.paths import normalize_data_home
from quantide.core.init_wizard_steps import WIZARD_TOTAL_STEPS
from quantide.data.models.app_state import AppState
from quantide.web.pages import init_wizard as init_wizard_page
from quantide.web.pages import wizard_layout, wizard_state, wizard_sync


@pytest.fixture(autouse=True)
def private_edition_wizard_cases(monkeypatch):
    """Keep legacy gateway-form cases exercising the shared private path."""
    monkeypatch.setattr("quantide.config.features.get_runtime_edition", lambda: "zillionaire")
    monkeypatch.setattr(
        init_wizard_page,
        "ensure_access_report",
        lambda state, **kw: {"history_ready": True, "realtime_ready": False},
    )
    monkeypatch.setattr(
        init_wizard_page,
        "load_access_report",
        lambda state: {"history_ready": True, "realtime_ready": False},
    )


class FakeRequest:
    def __init__(self, form_data, query_params=None):
        self._form_data = form_data
        self.query_params = query_params or {}

    async def form(self):
        return self._form_data


class FakePageRequest:
    def __init__(self, query_params=None):
        self.query_params = query_params or {}


class FakeInitWizard:
    def __init__(self):
        self.state = AppState(
            app_home="/existing/home",
            app_host="0.0.0.0",
            app_port=8130,
            app_prefix="/",
        )
        self.runtime_calls: list[dict[str, object]] = []
        self.gateway_calls: list[dict[str, object]] = []
        self.gateway_test_calls: list[dict[str, object]] = []
        self.data_calls: list[dict[str, object]] = []
        self.gateway_test_result = (True, "ok")
        self.updated_step: int | None = None
        self.initialization_starts: list[bool] = []
        self.complete_calls = 0

    def get_state(self, force_refresh: bool = False):
        return self.state

    def is_initialized(self):
        return self.state.init_completed

    def start_initialization(self, reset_step: bool = False):
        self.initialization_starts.append(reset_step)
        if reset_step:
            self.state.init_step = 1
        return self.state

    def save_runtime_config(self, home: str, host: str, port: int, prefix: str):
        self.runtime_calls.append(
            {
                "home": home,
                "host": host,
                "port": port,
                "prefix": prefix,
            }
        )
        self.state.app_home = home
        self.state.app_host = host
        self.state.app_port = port
        self.state.app_prefix = prefix

    def test_gateway_connection(
        self,
        server: str,
        port: int,
        prefix: str,
        api_key: str,
    ):
        self.gateway_test_calls.append(
            {
                "server": server,
                "port": port,
                "prefix": prefix,
                "api_key": api_key,
            }
        )
        return self.gateway_test_result

    def save_gateway_config(
        self,
        enabled: bool,
        server: str,
        port: int,
        prefix: str,
        api_key: str,
    ):
        self.gateway_calls.append(
            {
                "enabled": enabled,
                "server": server,
                "port": port,
                "prefix": prefix,
                "api_key": api_key,
            }
        )
        if enabled and not str(server).strip():
            raise ValueError("启用 gateway 时必须填写服务器地址")
        if enabled and not str(api_key).strip():
            raise ValueError("启用 gateway 时必须填写访问密钥")
        self.state.gateway_enabled = enabled
        self.state.gateway_server = server
        self.state.gateway_port = port
        self.state.gateway_base_url = prefix
        self.state.gateway_api_key = api_key

    def save_data_init_config(
        self,
        epoch: datetime.date,
        data_source: str,
        tushare_token: str,
        history_years: int,
        minute30_mode: str = "example_pool",
    ):
        self.data_calls.append(
            {
                "epoch": epoch,
                "data_source": data_source,
                "tushare_token": tushare_token,
                "history_years": history_years,
                "minute30_mode": minute30_mode,
            }
        )
        if data_source == "tushare" and not str(tushare_token).strip():
            raise ValueError("必须填写 Tushare Token")
        self.state.epoch = epoch
        self.state.data_source = data_source
        self.state.tushare_token = tushare_token
        self.state.history_years = history_years

    def update_step(self, step: int):
        self.updated_step = step
        self.state.init_step = step

    def complete_initialization(self):
        self.complete_calls += 1
        self.state.init_completed = True
        self.state.init_step = 6

    def get_completion_redirect(self):
        return "/"


@pytest.fixture(autouse=True)
def reset_init_wizard_page_state():
    wizard_state._sync_status = {
        "is_running": False,
        "current_task": "",
        "progress": 0,
        "stage": "",
        "message": "",
        "completed": False,
        "error": None,
    }
    init_wizard_page._set_download_error(None)
    init_wizard_page._set_reconfigure_mode(False)
    yield
    wizard_state._sync_status = {
        "is_running": False,
        "current_task": "",
        "progress": 0,
        "stage": "",
        "message": "",
        "completed": False,
        "error": None,
    }
    init_wizard_page._set_download_error(None)
    init_wizard_page._set_reconfigure_mode(False)


def test_runtime_form_state_uses_canonical_defaults():
    values = init_wizard_page._runtime_form_state({})

    assert values[init_wizard_page.RUNTIME_FORM_FIELDS["home"]] == normalize_data_home()
    assert values[init_wizard_page.RUNTIME_FORM_FIELDS["port"]] == 8130
    assert values[init_wizard_page.RUNTIME_FORM_FIELDS["prefix"]] == "/millionaire"
    assert values[init_wizard_page.RUNTIME_FORM_FIELDS["localhost_only"]] is True


def test_gateway_form_state_reads_persisted_prefix_alias():
    values = init_wizard_page._gateway_form_state({"gateway_base_url": "/gateway"})

    assert values[init_wizard_page.GATEWAY_FORM_FIELDS["prefix"]] == "/gateway"


def test_wizard_buttons_uses_shared_total_steps():
    assert init_wizard_page.WizardButtons.__defaults__ == (WIZARD_TOTAL_STEPS,)


def test_render_wizard_main_content_uses_three_region_layout():
    html = str(init_wizard_page._render_wizard_main_content(2, {"init_step": 2}))

    assert 'id="wizard-header-region"' in html
    assert 'id="wizard-body-region"' in html
    assert 'id="wizard-footer-region"' in html
    assert html.index('id="wizard-header-region"') < html.index('id="wizard-body-region"')
    assert html.index('id="wizard-body-region"') < html.index('id="wizard-footer-region"')


@pytest.mark.asyncio
async def test_handle_step_keeps_progress_indicator_in_main_container_swap(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    response = await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "1",
                "nav": "next",
            },
            query_params={"force": "true"},
        ),
        2,
    )

    html = str(response)

    assert 'id="step-indicator-wrapper"' in html
    assert "hx-swap-oob" not in html
    assert 'id="wizard-main-container"' not in html


@pytest.mark.asyncio
async def test_handle_step_runtime_config_uses_app_field_names(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "2",
                "nav": "next",
                "app_home": "/tmp/market-data",
                "app_port": "9100",
                "app_prefix": "/quantide",
                "localhost_only": "true",
            }
        ),
        3,
    )

    assert fake_wizard.runtime_calls == [
        {
            "home": "/tmp/market-data",
            "host": "127.0.0.1",
            "port": 9100,
            "prefix": "/quantide",
        }
    ]
    assert fake_wizard.updated_step == 3


@pytest.mark.asyncio
async def test_handle_step_runtime_config_accepts_legacy_field_names(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "2",
                "nav": "next",
                "home": "/tmp/legacy-home",
                "port": "9200",
                "prefix": "/legacy",
            }
        ),
        3,
    )

    assert fake_wizard.runtime_calls == [
        {
            "home": "/tmp/legacy-home",
            "host": "0.0.0.0",
            "port": 9200,
            "prefix": "/legacy",
        }
    ]
    assert fake_wizard.updated_step == 3


@pytest.mark.asyncio
async def test_handle_step_gateway_config_uses_canonical_field_names(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "6",
                "nav": "next",
                "gateway_enabled": "true",
                "gateway_server": "127.0.0.1",
                "gateway_port": "8001",
                "gateway_api_key": "gateway-key",
                "gateway_prefix": "/gateway",
            }
        ),
        7,
    )

    assert fake_wizard.gateway_test_calls == [
        {
            "server": "127.0.0.1",
            "port": 8001,
            "prefix": "/gateway",
            "api_key": "gateway-key",
        }
    ]
    assert fake_wizard.gateway_calls == [
        {
            "enabled": True,
            "server": "127.0.0.1",
            "port": 8001,
            "prefix": "/gateway",
            "api_key": "gateway-key",
        }
    ]
    assert fake_wizard.updated_step == 7


@pytest.mark.asyncio
async def test_handle_step_gateway_config_uses_persisted_prefix_alias_when_omitted(monkeypatch):
    fake_wizard = FakeInitWizard()
    fake_wizard.state.gateway_server = "persisted-host"
    fake_wizard.state.gateway_port = 8002
    fake_wizard.state.gateway_base_url = "/persisted"
    fake_wizard.state.gateway_api_key = "persisted-key"
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "6",
                "nav": "next",
            }
        ),
        7,
    )

    assert fake_wizard.gateway_test_calls == []
    assert fake_wizard.gateway_calls == [
        {
            "enabled": False,
            "server": "persisted-host",
            "port": 8002,
            "prefix": "/persisted",
            "api_key": "persisted-key",
        }
    ]
    assert fake_wizard.updated_step == 7


@pytest.mark.asyncio
async def test_handle_step_gateway_config_requires_api_key_when_enabled(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    response = await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "6",
                "nav": "next",
                "gateway_enabled": "true",
                "gateway_server": "127.0.0.1",
                "gateway_port": "8001",
                "gateway_api_key": "   ",
                "gateway_prefix": "/gateway",
            }
        ),
        7,
    )

    html = str(response)

    assert "启用 gateway 时必须填写访问密钥" in html
    assert fake_wizard.gateway_test_calls == []
    assert fake_wizard.updated_step is None


@pytest.mark.asyncio
async def test_handle_step_data_setup_uses_canonical_field_names(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "5",
                "nav": "next",
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "ts-token",
                "history_years": "3",
            }
        ),
        6,
    )

    assert fake_wizard.data_calls == [
        {
            "epoch": datetime.date(2024, 1, 1),
            "data_source": "tushare",
            "tushare_token": "ts-token",
            "history_years": 3,
            "minute30_mode": "example_pool",
        }
    ]
    assert fake_wizard.updated_step == 6


@pytest.mark.asyncio
async def test_handle_step_data_setup_blank_token_uses_baostock(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    async def _ok_check(*, force: bool = False):
        return None

    monkeypatch.setattr(init_wizard_page, "_check_configured_data_source", _ok_check)

    await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "5",
                "nav": "next",
                "epoch": "2024-01-01",
                "data_source": "auto",
                "tushare_token": "   ",
                "history_years": "1",
            }
        ),
        6,
    )

    assert fake_wizard.data_calls[-1]["data_source"] == "baostock"
    assert fake_wizard.data_calls[-1]["tushare_token"] == ""
    assert fake_wizard.updated_step == 6


@pytest.mark.asyncio
async def test_run_data_sync_failure_persists_error_to_step_six_header(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch, error="network broken")
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    html = str(
        init_wizard_page._render_wizard_main_content(
            7,
            fake_wizard.state.to_dict(),
            step_content=init_wizard_page.Step5_DataSetup(fake_wizard.state.to_dict()),
            current_step_value=7,
        )
    )
    assert wizard_state._sync_status["error"] == "network broken"
    assert "下载失败：network broken" in html
    assert fake_wizard.complete_calls == 0
    pipeline.run.assert_called_once_with("wizard-test")


@pytest.mark.asyncio
async def test_run_data_sync_clamps_future_start_to_calendar_end(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.history_start_date = datetime.date(2030, 1, 1)
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    params = pipeline.create_task.call_args_list[0].args[0]
    assert params.start_date == params.end_date == datetime.date(2024, 12, 31)
    assert fake_wizard.complete_calls == 1
    assert wizard_state._sync_status["completed"] is True
    assert wizard_state._sync_status["error"] is None


@pytest.mark.asyncio
async def test_handle_download_clears_stale_header_error_before_retry(monkeypatch):
    fake_wizard = FakeInitWizard()
    fake_wizard.state.tushare_token = "persisted-token"
    fake_wizard.state.epoch = datetime.date(2024, 1, 1)
    fake_wizard.state.history_years = 3
    fake_wizard.state.history_start_date = datetime.date(2021, 1, 1)
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    # This view test doesn't run a worker. Stub the scheduling boundary rather
    # than closing a coroutine after the real scheduler has claimed its slot.
    def start_download(*_args):
        wizard_sync.reset_core_sync_status()
        return True

    init_wizard_page._set_download_error("下载失败：old error")
    monkeypatch.setattr(init_wizard_page, "start_wizard_sync", start_download)

    response = await init_wizard_page.handle_download(
        FakeRequest(
            {
                "epoch": "2024-01-01",
                "data_source": "tushare",
                "tushare_token": "ts-token",
                "history_years": "3",
            }
        )
    )

    html = str(response)

    assert "下载失败：old error" not in html
    assert "sync-return-button" in html


@pytest.mark.asyncio
async def test_force_reconfigure_keeps_query_and_prefills_saved_values(monkeypatch):
    fake_wizard = FakeInitWizard()
    fake_wizard.state.init_completed = True
    fake_wizard.state.app_home = "/persisted/home"
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)

    await init_wizard_page.get(FakePageRequest({"force": "true"}))
    landing_html = str(init_wizard_page._render_wizard_main_content(1, fake_wizard.state.to_dict()))

    response = await init_wizard_page.handle_step(
        FakeRequest(
            {
                "_current_step": "1",
                "nav": "next",
            },
            query_params={"force": "true"},
        ),
        2,
    )
    html = str(response)

    assert fake_wizard.initialization_starts == [True]
    assert "/init-wizard/step/2?force=true" in landing_html
    assert "/init-wizard/step/3?force=true" in html
    assert "/persisted/home" in html


@pytest.mark.asyncio
async def test_handle_complete_redirects_to_root(monkeypatch):
    fake_wizard = FakeInitWizard()
    fake_wizard.state.init_completed = True
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)
    monkeypatch.setattr(
        init_wizard_page, "_bootstrap_runtime_for_initialized_app", lambda app: None
    )

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(root_app=None, runtime=None))
    )

    response = await init_wizard_page.handle_complete(request)
    html = str(response)

    assert fake_wizard.complete_calls == 1
    assert "window.location.href = '/'" in html


@pytest.mark.asyncio
async def test_run_data_sync_uses_complete_durable_pipeline(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    params = pipeline.create_task.call_args_list[0].args[0]
    assert params.start_date == fake_wizard.state.history_start_date
    assert params.end_date == datetime.date(2024, 12, 31)
    # Core initialization never carries the optional minute download; that is a
    # separate task (FR-5208/AC-5218).
    assert params.include_minute is False
    assert params.index_codes == wizard_sync.MAJOR_INDICES
    # Core pipeline and the example-pool minute job; the all-market follow-up
    # is a detached background job owned by the background sync helper.
    assert [call.args[0] for call in pipeline.run.call_args_list] == [
        "wizard-test",
        "wizard-test",
    ]
    assert wizard_state._sync_status["current_task"] == "wizard-test"
    assert fake_wizard.complete_calls == 1
    assert wizard_state._sync_status["completed"] is True


@pytest.mark.asyncio
async def test_run_data_sync_skips_minutes_when_the_wizard_chose_none(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "none"
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    # Core initialization never carries minutes; only the minute job does.
    assert pipeline.create_task.call_count == 1
    params = pipeline.create_task.call_args.args[0]
    assert params.include_minute is False
    assert params.minute_assets == []


@pytest.mark.asyncio
async def test_run_data_sync_downloads_the_example_pool_after_core_init(monkeypatch):
    from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M

    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "example_pool"
    backgrounds: list[dict[str, object]] = []
    monkeypatch.setattr(
        wizard_sync,
        "start_minute30_background_sync",
        lambda **kw: backgrounds.append(kw) or True,
    )
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    core, minute = [call.args[0] for call in pipeline.create_task.call_args_list]
    assert core.include_minute is False
    assert minute.include_minute is True
    assert minute.minute_assets == list(EXAMPLE_POOL_30M)
    assert backgrounds == [
        {
            "mode": "all_shsz",
            "origin": "minute30_one_off",
            "start": datetime.date(2024, 1, 1),
            "end": datetime.date(2024, 12, 31),
            "catch_up_after": False,
        }
    ]
    # Core initialization is reported complete regardless of the optional job.
    assert fake_wizard.complete_calls == 1
    assert wizard_state._sync_status["completed"] is True
    assert wizard_state._sync_status["is_running"] is False


@pytest.mark.asyncio
async def test_run_data_sync_clamps_minute30_window_to_one_year(monkeypatch):
    from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M

    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.history_start_date = datetime.date(2022, 1, 1)
    fake_wizard.state.minute30_mode = "example_pool"
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    core, minute = [call.args[0] for call in pipeline.create_task.call_args_list]
    assert core.start_date == datetime.date(2022, 1, 1)
    assert core.end_date == datetime.date(2024, 12, 31)
    assert minute.include_minute is True
    assert minute.minute_assets == list(EXAMPLE_POOL_30M)
    assert minute.start_date == datetime.date(2023, 12, 31)
    assert minute.end_date == datetime.date(2024, 12, 31)


@pytest.mark.asyncio
async def test_a_failing_minute_download_does_not_undo_core_initialization(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "example_pool"

    def _create(params):
        if params.include_minute:
            raise RuntimeError("minute source unavailable")
        return SimpleNamespace(task_id="wizard-test")

    pipeline.create_task.side_effect = _create
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    assert fake_wizard.complete_calls == 1
    assert wizard_state._sync_status["completed"] is True
    assert wizard_state._sync_status["minute30_error"]


@pytest.mark.asyncio
async def test_deferred_catch_up_waits_for_background_all_shsz(monkeypatch):
    """A recent-window wizard defers catch-up until the detached background ends."""
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.epoch = datetime.date(2023, 1, 1)
    fake_wizard.state.history_start_date = datetime.date(2024, 1, 1)
    fake_wizard.state.minute30_mode = "example_pool"
    observed: list[tuple[bool, bool, int]] = []
    backgrounds: list[dict[str, object]] = []

    async def _complete(app, *, catch_up=False):
        observed.append(
            (
                bool(catch_up),
                bool(wizard_state._sync_status.get("minute30_running")),
                pipeline.create_task.call_count,
            )
        )

    def _start_background(**kw):
        backgrounds.append(kw)
        return True

    monkeypatch.setattr(wizard_sync, "_complete_first_install", _complete)
    monkeypatch.setattr(
        wizard_sync, "start_minute30_background_sync", _start_background
    )
    app = SimpleNamespace(state=SimpleNamespace(root_app=None))
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date, app)
    assert observed == [(False, False, 2)]
    assert backgrounds and backgrounds[0]["catch_up_after"] is True
    assert wizard_state._sync_status["completed"] is True


@pytest.mark.asyncio
async def test_start_minute30_background_sync_is_detached_and_triggers_deferred_catch_up(
    monkeypatch,
):
    started = asyncio.Event()
    release = asyncio.Event()
    catchups: list[int] = []
    seen: dict[str, object] = {}

    async def _fake_run(
        state, start, end, request, observe_timeout=None, owner_id=None, origin=""
    ):
        seen.update(start=start, end=end, origin=origin, observe_timeout=observe_timeout)
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(wizard_sync, "_run_minute30_sync", _fake_run)
    monkeypatch.setattr(
        wizard_sync, "_schedule_maintenance_catch_up", lambda: catchups.append(1)
    )
    fake_state = SimpleNamespace(
        app_home="/tmp/fake-home",
        epoch=datetime.date(2023, 1, 1),
        history_start_date=datetime.date(2024, 1, 1),
    )
    monkeypatch.setattr(
        wizard_sync.init_wizard, "get_state", lambda force_refresh=False: fake_state
    )
    monkeypatch.setattr("quantide.data.init_data", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        wizard_sync.calendar, "last_trade_date", lambda: datetime.date(2024, 12, 31)
    )
    previous_owner = wizard_sync._minute30_owner_id
    previous_status = dict(wizard_state._sync_status)
    wizard_sync._minute30_owner_id = None
    wizard_state._sync_status["minute30_running"] = False
    try:
        started_ok = wizard_sync.start_minute30_background_sync(
            "all_shsz",
            "minute30_one_off",
            start=datetime.date(2024, 2, 1),
            end=datetime.date(2024, 12, 31),
            catch_up_after=True,
        )
        assert started_ok is True
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert seen["start"] == datetime.date(2024, 2, 1)
        assert seen["end"] == datetime.date(2024, 12, 31)
        assert seen["origin"] == "minute30_one_off"
        assert seen["observe_timeout"] is None
        assert catchups == []
        release.set()
        for _ in range(100):
            if catchups:
                break
            await asyncio.sleep(0.01)
        assert catchups == [1]
    finally:
        release.set()
        await wizard_sync.stop_wizard_sync()
        wizard_sync._minute30_owner_id = previous_owner
        wizard_state._sync_status.clear()
        wizard_state._sync_status.update(previous_status)


@pytest.mark.asyncio
async def test_run_data_sync_enables_catch_up_when_wizard_started_after_epoch(monkeypatch):
    fake_wizard, _pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.epoch = datetime.date(2024, 1, 1)
    fake_wizard.state.history_start_date = datetime.date(2024, 6, 1)
    fake_wizard.state.minute30_mode = "none"
    observed: list[bool] = []
    monkeypatch.setattr(
        "quantide.web.pages.wizard_runtime.bootstrap_runtime_for_initialized_app",
        lambda target, *, catch_up=True: observed.append(catch_up) or True,
    )
    app = SimpleNamespace(state=SimpleNamespace(root_app=None))
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date, app)
    assert observed == [True]


@pytest.mark.asyncio
async def test_run_data_sync_skips_catch_up_when_wizard_covers_epoch(monkeypatch):
    fake_wizard, _pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.epoch = datetime.date(2024, 1, 1)
    fake_wizard.state.history_start_date = datetime.date(2023, 1, 1)
    fake_wizard.state.minute30_mode = "none"
    observed: list[bool] = []
    monkeypatch.setattr(
        "quantide.web.pages.wizard_runtime.bootstrap_runtime_for_initialized_app",
        lambda target, *, catch_up=True: observed.append(catch_up) or True,
    )
    app = SimpleNamespace(state=SimpleNamespace(root_app=None))
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date, app)
    assert observed == [False]


@pytest.mark.asyncio
async def test_run_data_sync_example_pool_success_starts_background_all_shsz(monkeypatch):
    fake_wizard, _pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "example_pool"
    backgrounds: list[dict[str, object]] = []
    monkeypatch.setattr(
        wizard_sync,
        "start_minute30_background_sync",
        lambda **kw: backgrounds.append(kw) or True,
    )
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    from quantide.web.pages.system.jobs import MINUTE30_ORIGIN

    assert len(backgrounds) == 1
    assert backgrounds[0]["mode"] == "all_shsz"
    assert backgrounds[0]["origin"] == MINUTE30_ORIGIN
    assert wizard_state._sync_status["completed"] is True
    assert wizard_state._sync_status["is_running"] is False


@pytest.mark.asyncio
async def test_run_data_sync_all_shsz_is_detached_after_init_completes(monkeypatch):
    from quantide.web.pages.system.jobs import MINUTE30_ORIGIN

    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "all_shsz"
    events: list[tuple[str, object]] = []

    async def _complete(app, *, catch_up=False):
        events.append(("complete", bool(catch_up)))

    def _start_background(**kw):
        events.append(("start", kw))
        return True

    monkeypatch.setattr(wizard_sync, "_complete_first_install", _complete)
    monkeypatch.setattr(
        wizard_sync, "start_minute30_background_sync", _start_background
    )
    app = SimpleNamespace(state=SimpleNamespace(root_app=None))
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date, app)
    assert pipeline.create_task.call_count == 1
    assert events[0] == ("complete", False)
    assert events[1][0] == "start"
    start_kw = events[1][1]
    assert isinstance(start_kw, dict)
    assert start_kw["mode"] == "all_shsz"
    assert start_kw["origin"] == MINUTE30_ORIGIN
    assert wizard_state._sync_status["completed"] is True
    assert wizard_state._sync_status["is_running"] is False


@pytest.mark.asyncio
async def test_run_data_sync_none_choice_never_chains_all_shsz(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "none"
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    assert pipeline.create_task.call_count == 1
    assert all(not call.args[0].minute_assets for call in pipeline.create_task.call_args_list)


@pytest.mark.asyncio
async def test_run_data_sync_failed_example_pool_does_not_chain_all_shsz(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch)
    fake_wizard.state.minute30_mode = "example_pool"
    backgrounds: list[dict[str, object]] = []
    monkeypatch.setattr(
        wizard_sync,
        "start_minute30_background_sync",
        lambda **kw: backgrounds.append(kw) or True,
    )

    def _create(params):
        if params.include_minute and params.minute_assets:
            raise RuntimeError("minute source unavailable")
        return SimpleNamespace(task_id="wizard-test")

    pipeline.create_task.side_effect = _create
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    # Core + failed example-pool task only; no all-market follow-up.
    assert pipeline.create_task.call_count == 2
    assert backgrounds == []


@pytest.mark.asyncio
async def test_cancelled_example_pool_job_does_not_chain_all_shsz(monkeypatch):
    async def _cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(wizard_sync, "wait_for_sync", _cancelled)
    owner = "cancel-owner"
    previous_owner = wizard_sync._minute30_owner_id
    wizard_sync._minute30_owner_id = owner
    try:
        with pytest.raises(asyncio.CancelledError):
            await wizard_sync._drive_minute30_job("task-1", owner)
    finally:
        wizard_sync._minute30_owner_id = previous_owner


@pytest.mark.asyncio
async def test_run_data_sync_fails_when_daily_basic_fails(monkeypatch):
    fake_wizard, pipeline = _mock_wizard_pipeline(monkeypatch, error="daily_basic: mv failed")
    await wizard_sync._run_data_sync(fake_wizard.state.history_start_date)
    assert fake_wizard.complete_calls == 0
    assert wizard_state._sync_status["completed"] is False
    assert wizard_state._sync_status["error"] == "daily_basic: mv failed"
    assert wizard_state._sync_status["is_running"] is False


def _mock_wizard_pipeline(monkeypatch, error=""):
    from unittest.mock import MagicMock

    fake_wizard = FakeInitWizard()
    fake_wizard.state.history_start_date = datetime.date(2024, 1, 1)
    monkeypatch.setattr(wizard_sync, "init_wizard", fake_wizard)
    monkeypatch.setattr(wizard_sync.calendar, "update", lambda: None)
    monkeypatch.setattr(
        wizard_sync.calendar, "last_trade_date", lambda: datetime.date(2024, 12, 31)
    )
    monkeypatch.setattr("quantide.data.init_data", lambda home, init_db=True: None)
    pipeline = MagicMock()
    pipeline.create_task.return_value = SimpleNamespace(task_id="wizard-test")
    pipeline.run.return_value = not error
    pipeline.get_task.return_value = SimpleNamespace(
        error=error, message="完成", progress=100, status="failed" if error else "done"
    )
    monkeypatch.setattr(wizard_sync, "data_sync_service", pipeline)
    # A successful example_pool run chains the all-market background sync; keep
    # tests from spawning a real background task unless they assert on it.
    monkeypatch.setattr(wizard_sync, "start_minute30_background_sync", lambda **kw: False)
    return fake_wizard, pipeline


def test_step5_uses_optional_tushare_without_redundant_source_select():
    html = str(init_wizard_page.Step5_DataSetup({"data_source": "tushare"}))

    assert html.count('name="data_source"') == 1
    assert "<uk-select" not in html
    assert 'value="demo_bundle"' not in html
    assert 'value="auto"' in html
    assert "内置离线体验数据包" not in html
    assert "https://tushare.pro" in html
    assert "数据源差异" in html


def test_step5_tushare_shows_optional_token_and_download_range():
    html = str(init_wizard_page.Step5_DataSetup({"data_source": "tushare"}))

    assert "Tushare 访问密钥" in html
    assert "数据起始日" in html
    assert "首次下载时长（年）" in html
    assert "数据源差异" in html
    assert "高级设置" in html


def test_step5_blank_token_keeps_optional_tushare_and_baostock_hint():
    html = str(init_wizard_page.Step5_DataSetup({"data_source": "baostock", "tushare_token": ""}))

    assert "Tushare 访问密钥" in html
    assert "数据起始日" in html
    assert "首次下载时长（年）" in html
    assert (
        "30分钟线由 BaoStock 提供，在请求时可能受限额影响，建议保持默认以便快速演示；后续可在系统设置中打开"
        in html
    )


def test_step5_defaults_to_one_year_and_shows_token_date_range_and_probe():
    html = str(init_wizard_page.Step5_DataSetup({}))

    assert 'value="1"' in html
    assert "Tushare 访问密钥" in html
    assert "数据起始日" in html
    assert "首次下载时长" in html
    assert "data-source-checking" in html
    assert "内置体验包" not in html


def test_step5_heading_explains_optional_tushare_and_download_scope():
    description = wizard_layout._get_step_meta(5)["description"]

    assert "互斥" not in description
    assert "Tushare Pro" in description
    assert "BaoStock" in description


@pytest.mark.asyncio
async def test_update_data_source_route_keeps_check_button_label():
    response = await init_wizard_page.handle_update_data_source(
        FakeRequest({"data_source": "baostock", "tushare_token": ""})
    )
    html = str(response)

    assert "Tushare 访问密钥" in html
    assert "数据源差异" in html
    assert "检测并继续" in html
    assert "启用体验包并继续" not in html


def test_wizard_step_definitions_put_ai_before_data_sources():
    from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP, WIZARD_STEP_DEFINITIONS

    names = dict(WIZARD_STEP_DEFINITIONS)
    assert names[4] == "配置 AI 助手"
    assert names[5] == "配置数据源"
    assert names[6] == "配置实时行情"
    assert names[7] == "数据准备与完成"
    assert WIZARD_FINAL_STEP == 7


def test_ai_step_description_and_card_hide_redundant_skip_copy():
    description = wizard_layout._get_step_meta(4)["description"]
    assert (
        description
        == "使用 AI 助手可以帮你写因子，从而拓展出自己的策略。要使用 AI 助手，您需要配置大模型提供商。"
    )

    html = str(init_wizard_page.Step4_AI())
    assert "这一步可以跳过；不配置 AI 不会影响数据、因子、回测和仿真功能。" not in html
    assert "测试连接并保存" in html
    assert "可直接点击下一步跳过" in html
    assert 'name="model"' in html


@pytest.mark.asyncio
async def test_save_ai_step_skips_cleanly_when_blank(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)
    monkeypatch.setattr(init_wizard_page, "load_ai_assistant_config", lambda: None)
    saved = []
    monkeypatch.setattr(
        init_wizard_page, "save_ai_assistant_config", lambda config: saved.append(config)
    )

    assert await init_wizard_page._save_ai_step({}, 5) is None
    assert saved == []


@pytest.mark.asyncio
async def test_save_ai_step_persists_provided_model(monkeypatch):
    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)
    monkeypatch.setattr(init_wizard_page, "load_ai_assistant_config", lambda: None)
    saved = []
    monkeypatch.setattr(
        init_wizard_page, "save_ai_assistant_config", lambda config: saved.append(config)
    )

    result = await init_wizard_page._save_ai_step(
        {
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-step-secret",
            "model": "model-a",
        },
        5,
    )

    assert result is None
    assert [config.model for config in saved] == ["model-a"]
    assert saved[0].api_key == "sk-step-secret"


@pytest.mark.asyncio
async def test_save_ai_step_probes_blank_models_instead_of_trusting_models_list(monkeypatch):
    from quantide.service.ai_assistant import AIConnectivityResult

    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)
    monkeypatch.setattr(init_wizard_page, "load_ai_assistant_config", lambda: None)
    monkeypatch.setattr(
        init_wizard_page,
        "fetch_ai_models",
        lambda config: (_ for _ in ()).throw(AssertionError("must probe the model")),
    )
    monkeypatch.setattr(
        init_wizard_page,
        "test_ai_connection",
        lambda config: AIConnectivityResult(
            True, "ok", "连接成功", 200, "chat_completions", "model-b"
        ),
    )
    saved = []
    monkeypatch.setattr(
        "quantide.service.ai_assistant.save_ai_assistant_config",
        lambda config: saved.append(config),
    )

    result = await init_wizard_page._save_ai_step(
        {"base_url": "https://api.example.com/v1", "api_key": "sk-step-secret"}, 5
    )

    assert result is None
    assert [config.model for config in saved] == ["model-b"]


@pytest.mark.asyncio
async def test_save_ai_step_reports_failure_and_skip_hint(monkeypatch):
    from quantide.service.ai_assistant import AIConnectivityResult

    fake_wizard = FakeInitWizard()
    monkeypatch.setattr(init_wizard_page, "init_wizard", fake_wizard)
    monkeypatch.setattr(init_wizard_page, "load_ai_assistant_config", lambda: None)
    monkeypatch.setattr(
        init_wizard_page,
        "test_ai_connection",
        lambda config: AIConnectivityResult(False, "auth_failed", "鉴权失败"),
    )

    result = await init_wizard_page._save_ai_step(
        {"base_url": "https://api.example.com/v1", "api_key": "sk-step-secret"}, 5
    )

    html = str(result)
    assert "鉴权失败" in html
    assert "auth_failed" in html
    assert "如暂不配置 AI" in html
    assert "sk-step-secret" not in html


def _access_report_fixture():
    return {
        "source": "tushare",
        "checks": [
            {"endpoint": "daily", "label": "历史日线", "status": "ok", "message": "样本通过"},
            {"endpoint": "rt_k", "label": "实时行情快照", "status": "denied", "message": "无权限"},
            {
                "endpoint": "rt_min",
                "label": "实时分钟接口权限",
                "status": "ok",
                "message": "样本通过",
            },
        ],
    }


def test_access_report_on_data_step_hides_realtime_checks():
    from quantide.web.pages import wizard_data_views

    html = str(wizard_data_views.AccessReport(_access_report_fixture()))

    assert "历史日线" in html
    assert "实时行情快照" not in html
    assert "实时分钟接口权限" not in html


def test_access_report_on_history_confirmation_keeps_only_rtk_for_tushare():
    from quantide.web.pages import wizard_data_views

    html = str(wizard_data_views.AccessReport(_access_report_fixture(), show_realtime=True))

    assert "历史日线" in html
    assert "实时行情快照" in html
    assert "实时分钟接口权限" not in html
    assert "实时快照与实时分钟是可选项" not in html
    assert "此检查验证所选首次下载窗口" not in html


def test_history_confirmation_omits_realtime_checks_when_tencent_is_selected(monkeypatch):
    from quantide.web.pages import wizard_data_views

    monkeypatch.setattr(wizard_data_views, "realtime_source", lambda: "tencent")
    monkeypatch.setattr(
        wizard_data_views,
        "load_access_report",
        lambda _state: _access_report_fixture(),
    )
    html = str(
        wizard_data_views.HistoryConfirmation({"data_source": "tushare", "epoch": "2024-01-01"})
    )

    assert "实时行情快照" not in html
    assert "实时分钟接口权限" not in html
    assert "将下载证券列表、交易日历、日线、复权因子、ST、涨跌停及指数历史数据。" in html
    assert "30 分钟历史数据" not in html
