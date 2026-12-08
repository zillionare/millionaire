"""AC-6008: the initialization wizard is driven by real config, not dev stubs.

These tests pin the wizard UI modules only: they must contain no dev-stub
branch or import, must render the real production forms for an ordinary
profile, and must ignore the legacy ``QUANTIDE_ENABLE_DEV_STUBS`` switch.
"""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest

from quantide.config.dev_stubs import DEV_STUBS_ENV_VAR

WIZARD_MODULES = (
    "init_wizard.py",
    "wizard_step_views.py",
    "wizard_components.py",
    "wizard_layout.py",
    "wizard_realtime.py",
    "wizard_runtime.py",
)


@pytest.fixture()
def legacy_stub_switch(monkeypatch):
    """Turn the retired environment switch on for the whole test."""
    monkeypatch.setenv(DEV_STUBS_ENV_VAR, "1")
    return monkeypatch


def _module_source(name: str) -> str:
    import quantide.web.pages as pages

    return (Path(pages.__file__).parent / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", WIZARD_MODULES)
def test_wizard_module_has_no_dev_stub_reference(name: str) -> None:
    source = _module_source(name)

    assert "dev_stub" not in source
    assert "DEV_STUB" not in source
    assert "开发 Stub" not in source


def test_welcome_step_renders_real_production_text(legacy_stub_switch) -> None:
    from quantide.web.pages import wizard_step_views

    html = str(wizard_step_views.Step1_Welcome())

    assert "配置数据源并检查账号权限" in html
    assert "配置实时行情数据源" in html
    assert "开发 Stub" not in html
    assert "样本数据" not in html


def test_step_meta_stays_on_the_real_steps(legacy_stub_switch) -> None:
    from quantide.web.pages.wizard_components import _get_step_meta

    assert _get_step_meta(5)["title"] == "配置历史数据"
    assert _get_step_meta(6)["title"] == "配置实时行情数据源"
    assert "Stub" not in _get_step_meta(5)["description"]
    assert "Stub" not in _get_step_meta(6)["description"]


def test_data_step_renders_the_real_form_for_an_ordinary_profile(legacy_stub_switch) -> None:
    from quantide.web.pages import wizard_step_views
    from quantide.web.pages.wizard_state import DATA_INIT_FORM_FIELDS

    state = {
        DATA_INIT_FORM_FIELDS["epoch"]: "2005-01-01",
        DATA_INIT_FORM_FIELDS["data_source"]: "tushare",
        DATA_INIT_FORM_FIELDS["tushare_token"]: "",
        DATA_INIT_FORM_FIELDS["history_years"]: 1,
        DATA_INIT_FORM_FIELDS["minute30_mode"]: "example_pool",
    }
    html = str(wizard_step_views.Step5_DataSetup(state))

    assert "Tushare 访问密钥" in html
    assert "首次下载时长" in html
    assert 'name="minute30_mode"' in html
    assert "当前进程已启用开发 Stub 模式" not in html


def test_gateway_step_uses_the_real_edition_branch(legacy_stub_switch, monkeypatch) -> None:
    from quantide.web.pages import wizard_data_views, wizard_step_views

    monkeypatch.setattr(
        wizard_data_views,
        "load_access_report",
        lambda state: {"history_ready": True, "realtime_ready": False},
    )
    monkeypatch.setattr(wizard_data_views, "_realtime_choice", lambda: ("none", False))

    html = str(wizard_step_views.Step4_Gateway({}))

    # CE renders the realtime decision card; no stub runtime facts are shown.
    assert "实时行情" in html
    assert "开发 Stub" not in html
    assert "gateway" not in html.lower() or "Stub" not in html


def test_step_five_button_asks_for_a_real_source_check(legacy_stub_switch) -> None:
    from quantide.web.pages import wizard_layout

    html = str(wizard_layout.WizardButtons(5))

    assert "检测并继续" in html
    assert "/init-wizard/download" not in html


def test_download_buttons_are_not_replaced_by_a_stub_import(
    legacy_stub_switch, monkeypatch
) -> None:
    from types import SimpleNamespace

    from quantide.web.pages import wizard_layout

    monkeypatch.setattr(
        wizard_layout,
        "init_wizard",
        SimpleNamespace(get_state=lambda: SimpleNamespace(init_completed=False)),
    )
    html = str(wizard_layout.WizardButtons(7))

    assert "/init-wizard/download" in html
    assert "开始下载历史数据" in html


def test_completion_step_requires_real_initialization(legacy_stub_switch) -> None:
    from quantide.web.pages import wizard_step_views

    html = str(wizard_step_views.Step6_Complete({"init_completed": False}))

    assert "数据源配置已保存" in html
    assert "配置已保存，您可以立即进入系统开始使用。" not in html


def test_complete_route_refuses_without_a_real_download(legacy_stub_switch) -> None:
    import asyncio
    from types import SimpleNamespace

    from quantide.web.pages import init_wizard

    class _Wizard:
        def get_state(self, force_refresh: bool = False):
            return SimpleNamespace(init_completed=False, to_dict=lambda: {})

    previous = init_wizard.init_wizard
    init_wizard.init_wizard = _Wizard()
    try:
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        response = asyncio.run(init_wizard.handle_complete(request))
    finally:
        init_wizard.init_wizard = previous

    assert "请先完成历史数据下载" in response.__html__()


def test_realtime_choice_still_requires_a_real_history_check(
    legacy_stub_switch, monkeypatch
) -> None:
    from quantide.web.pages import wizard_realtime

    monkeypatch.setattr(wizard_realtime, "supports_live_trading", lambda: False)
    monkeypatch.setattr(wizard_realtime, "init_wizard", SimpleWizard(datetime.datetime(2026, 1, 1)))
    monkeypatch.setattr(wizard_realtime, "load_access_report", lambda state: {})

    with pytest.raises(ValueError, match="请先完成数据源配置"):
        wizard_realtime.configure_wizard_realtime({})


class SimpleWizard:
    def __init__(self, _stamp: datetime.datetime) -> None:
        self._stamp = _stamp

    def get_state(self, force_refresh: bool = False):
        from types import SimpleNamespace

        return SimpleNamespace(app_home="/tmp/home")
