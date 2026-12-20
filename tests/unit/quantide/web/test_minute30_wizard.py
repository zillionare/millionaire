"""Wizard 30-minute options and the persisted choice."""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.data.models.app_state import AppState
from quantide.web.pages.wizard_state import DATA_INIT_FORM_FIELDS


def test_three_options_are_rendered():
    from quantide.web.pages import wizard_step_views

    state = {
        DATA_INIT_FORM_FIELDS["epoch"]: "2005-01-01",
        DATA_INIT_FORM_FIELDS["data_source"]: "tushare",
        DATA_INIT_FORM_FIELDS["tushare_token"]: "token",
        DATA_INIT_FORM_FIELDS["history_years"]: 1,
        DATA_INIT_FORM_FIELDS["minute30_mode"]: "example_pool",
    }
    html = str(wizard_step_views.Step5_DataSetup(state))
    assert "示例标的" in html
    assert "完成后后台补齐全部沪深" in html
    assert "全部沪深标的" in html
    assert "暂不下载" in html
    assert "minute30_mode" in html


def test_default_is_example_pool():
    from quantide.web.pages import wizard_step_views

    state = {
        DATA_INIT_FORM_FIELDS["epoch"]: "2005-01-01",
        DATA_INIT_FORM_FIELDS["data_source"]: "tushare",
        DATA_INIT_FORM_FIELDS["tushare_token"]: "token",
        DATA_INIT_FORM_FIELDS["history_years"]: 1,
    }
    html = str(wizard_step_views.Step5_DataSetup(state))
    assert 'value="example_pool" selected' in html


def test_normalizer_falls_back_to_example_pool():
    from quantide.web.pages.wizard_state import _normalize_minute30_mode

    field = DATA_INIT_FORM_FIELDS["minute30_mode"]
    assert _normalize_minute30_mode({}) == "example_pool"
    assert _normalize_minute30_mode({field: "bogus"}) == "example_pool"
    assert _normalize_minute30_mode({field: "all_shsz"}) == "all_shsz"
    assert _normalize_minute30_mode({field: "none"}) == "none"


@pytest.mark.parametrize("mode", ["example_pool", "all_shsz", "none"])
def test_app_state_round_trips_the_mode(mode):
    state = AppState(minute30_mode=mode)
    assert AppState.from_dict(state.to_dict()).minute30_mode == mode


def test_app_state_rejects_unknown_mode():
    assert AppState(minute30_mode="bogus").minute30_mode == "example_pool"


def test_save_config_persists_the_mode(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.service.init_wizard import init_wizard

    previous = set_app_config_dir_override(tmp_path)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(tmp_path))
    try:
        init_wizard.save_data_init_config(
            epoch=dt.date(2024, 1, 1),
            data_source="tushare",
            tushare_token="token",
            history_years=1,
            minute30_mode="none",
        )
        assert init_wizard.get_state(force_refresh=True).minute30_mode == "none"
    finally:
        set_app_config_dir_override(previous)


def test_save_config_rejects_unknown_mode(tmp_path, monkeypatch):
    from quantide.config.paths import set_app_config_dir_override
    from quantide.service.init_wizard import init_wizard

    previous = set_app_config_dir_override(tmp_path)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(tmp_path))
    try:
        with pytest.raises(ValueError, match="30 分钟线"):
            init_wizard.save_data_init_config(
                epoch=dt.date(2024, 1, 1),
                data_source="tushare",
                tushare_token="token",
                history_years=1,
                minute30_mode="bogus",
            )
    finally:
        set_app_config_dir_override(previous)
