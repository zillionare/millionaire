import datetime
from pathlib import Path

import pytest

from quantide.config.branding import DEFAULT_EDITION, get_branding
from quantide.config.output_paths import temporary_runtime_dir
import quantide.config.settings as settings_module
from quantide.config.settings import (
    DEFAULT_TIMEZONE,
    get_data_home,
    get_data_source,
    get_dingtalk_access_token,
    get_dingtalk_secret,
    get_epoch,
    get_mail_receivers,
    get_mail_sender,
    get_mail_server,
    get_settings,
    get_timezone,
    get_tushare_token,
)
from quantide.data.models.app_state import AppState


@pytest.fixture(autouse=True)
def _restore_persisted_app_state():
    """Keep this module's ``app_state`` writes out of later tests."""
    from quantide.data.sqlite import db

    previous = None
    if db._initialized:
        try:
            previous = db["app_state"].get(1)
        except Exception:
            previous = None
    try:
        yield
    finally:
        if db._initialized:
            if previous is None:
                try:
                    db["app_state"].delete(1)
                except Exception:
                    pass
            else:
                db["app_state"].upsert(dict(previous), pk="id")


class FailingTable:
    def get(self, _pk):
        raise RuntimeError("table missing")


class SequenceTable:
    def __init__(self, results):
        self._results = list(results)

    def get(self, _pk):
        if not self._results:
            return None
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeDb:
    def __init__(self, table):
        self._initialized = True
        self._table = table

    def __getitem__(self, name: str):
        assert name == "app_state"
        return self._table


def test_get_settings_uses_defaults_when_db_is_unavailable(monkeypatch):
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)
    monkeypatch.setattr(settings_module, "_load_app_state", lambda: None)

    settings = get_settings()

    assert settings.edition == DEFAULT_EDITION
    assert settings.product_name == get_branding().product_name
    assert settings.release_package == get_branding().release_package
    assert settings.app_home == str(temporary_runtime_dir() / "market")
    assert settings.app_host == "127.0.0.1"
    assert settings.app_port == 8130
    assert settings.app_prefix == "/millionaire"
    assert settings.gateway_enabled is False
    assert settings.gateway_base_url == ""
    assert settings.livequote_mode == "gateway"
    assert settings.runtime_mode == "paper"
    assert settings.data_source == "tushare"
    assert settings.epoch == datetime.date(2015, 1, 1)
    assert settings.timezone == DEFAULT_TIMEZONE


def test_epoch_defaults_and_saved_override(db):
    from quantide.web.pages.wizard_state import DATA_INIT_DEFAULTS

    assert AppState().epoch == datetime.date(2015, 1, 1)
    assert DATA_INIT_DEFAULTS["epoch"] == "2015-01-01"
    saved = AppState(epoch=datetime.date(2005, 1, 1))
    db["app_state"].upsert(saved.to_dict(), pk="id")
    assert get_settings().epoch == saved.epoch


def test_app_state_defaults_bind_localhost():
    state = AppState()
    assert state.app_host == "127.0.0.1"
    assert state.app_prefix == "/millionaire"


def test_get_settings_honors_explicit_non_localhost_app_host(db):
    db["app_state"].upsert(
        AppState(app_host="0.0.0.0").to_dict(),
        pk="id",
    )

    assert get_settings().app_host == "0.0.0.0"


def test_start_script_binds_localhost_unless_explicitly_overridden():
    project_root = Path(__file__).resolve().parents[4]
    script = (project_root / "start.sh").read_text(encoding="utf-8")

    assert '"--host" "0.0.0.0"' not in script
    assert "python -m quantide.cli" in script


def test_module_entrypoint_binds_localhost_unless_explicitly_overridden():
    project_root = Path(__file__).resolve().parents[4]
    source = (project_root / "quantide" / "app.py").read_text(encoding="utf-8")

    assert "effective_address()" in source


def test_get_settings_prefers_app_state(db, tmp_path: Path):
    db["app_state"].upsert(
        AppState(
            app_home=str(tmp_path),
            app_prefix="/db-prefix",
            gateway_enabled=True,
            gateway_scheme="https",
            gateway_server="gateway.internal",
            gateway_port=8443,
            gateway_base_url="/qmt",
            gateway_username="db-admin",
            gateway_password="db-secret",
            gateway_timeout=30,
            livequote_mode="gateway",
                runtime_mode="live",
            data_source="tushare",
        ).to_dict(),
        pk="id",
    )

    settings = get_settings()
    assert settings.edition == DEFAULT_EDITION
    assert settings.app_home == str(tmp_path)
    assert settings.app_prefix == "/db-prefix"
    assert settings.gateway_base_url == "https://gateway.internal:8443/qmt"
    assert settings.gateway_username == "db-admin"
    assert settings.gateway_password == "db-secret"
    assert settings.gateway_timeout == 30
    assert settings.livequote_mode == "gateway"
    assert settings.runtime_mode == "paper"
    assert settings.data_source == "tushare"


def test_get_settings_allows_db_to_disable_gateway(db):
    db["app_state"].upsert(
        AppState(
            gateway_enabled=False,
            gateway_server="gateway.internal",
            gateway_port=8443,
            gateway_base_url="/qmt",
            livequote_mode="none",
            runtime_mode="backtest",
            data_source="tushare",
        ).to_dict(),
        pk="id",
    )

    settings = get_settings()
    assert settings.gateway_enabled is False
    assert settings.livequote_mode == "none"
    assert settings.runtime_mode == "backtest"


def test_setting_helpers_follow_db_state(db, tmp_path: Path):
    db["app_state"].upsert(
        AppState(
            app_home=str(tmp_path),
            epoch=datetime.date(2020, 1, 2),
        ).to_dict(),
        pk="id",
    )

    assert get_data_home() == str(tmp_path)
    assert get_epoch() == datetime.date(2020, 1, 2)
    assert get_timezone() == DEFAULT_TIMEZONE


def test_notify_and_token_helpers_follow_db_state(db):
    db["app_state"].upsert(
        AppState(
            notify_dingtalk_access_token="db-token",
            notify_dingtalk_secret="db-secret",
            notify_mail_to="a@example.com,b@example.com",
            notify_mail_from="db-from@example.com",
            notify_mail_server="smtp.db.example.com",
            data_source="tushare",
            tushare_token="db-ts-token",
        ).to_dict(),
        pk="id",
    )

    assert get_data_source() == "tushare"
    assert get_dingtalk_access_token() == "db-token"
    assert get_dingtalk_secret() == "db-secret"
    assert get_mail_receivers() == ["a@example.com", "b@example.com"]
    assert get_mail_sender() == "db-from@example.com"
    assert get_mail_server() == "smtp.db.example.com"
    assert get_tushare_token() == "db-ts-token"


def test_load_app_state_logs_repeated_failure_once(monkeypatch):
    messages: list[str] = []

    monkeypatch.setattr(settings_module, "_LAST_APP_STATE_LOAD_ERROR", None)
    monkeypatch.setattr("quantide.data.sqlite.db", FakeDb(FailingTable()))
    monkeypatch.setattr(settings_module.logger, "debug", messages.append)

    assert settings_module._load_app_state() is None
    assert settings_module._load_app_state() is None
    assert messages == ["load app_state failed: table missing"]


def test_load_app_state_resets_failure_marker_after_success(monkeypatch):
    messages: list[str] = []
    table = SequenceTable(
        [
            RuntimeError("table missing"),
            {"id": 1},
            RuntimeError("table missing"),
        ]
    )

    monkeypatch.setattr(settings_module, "_LAST_APP_STATE_LOAD_ERROR", None)
    monkeypatch.setattr("quantide.data.sqlite.db", FakeDb(table))
    monkeypatch.setattr(
        "quantide.data.models.app_state.AppState.from_dict",
        staticmethod(lambda row: row),
    )
    monkeypatch.setattr(settings_module.logger, "debug", messages.append)

    assert settings_module._load_app_state() is None
    assert settings_module._load_app_state() == {"id": 1}
    assert settings_module._load_app_state() is None
    assert messages == [
        "load app_state failed: table missing",
        "load app_state failed: table missing",
    ]


def test_app_state_can_project_to_settings(tmp_path: Path):
    state = AppState(app_home=str(tmp_path), app_prefix="/demo", data_source="tushare")

    settings = state.to_settings()

    assert settings.app_home == str(tmp_path)
    assert settings.app_prefix == "/demo"


def test_get_settings_ignores_legacy_dev_stub_switch(monkeypatch, tmp_path: Path):
    """AC-6008: the retired QUANTIDE_ENABLE_DEV_STUBS switch no longer rewrites settings."""
    monkeypatch.setenv("QUANTIDE_ENABLE_DEV_STUBS", "1")
    monkeypatch.setattr(
        settings_module,
        "_load_app_state",
        lambda: AppState(
            app_home=str(tmp_path),
            gateway_enabled=False,
            gateway_server="real-gateway",
            gateway_port=9000,
            gateway_base_url="/real",
            livequote_mode="none",
            runtime_mode="backtest",
            runtime_broker_adapter="",
            data_source="csv",
            tushare_token="real-token",
        ),
    )

    settings = get_settings()

    # Effective settings come only from persisted AppState; no stub overlay.
    assert settings.gateway_enabled is False
    assert settings.gateway_server == "real-gateway"
    assert settings.gateway_port == 9000
    assert settings.runtime_mode == "backtest"
    assert settings.data_source == "csv"
    assert not hasattr(settings_module, "_apply_dev_stub_overrides")


def test_cheat_on_close_lead_minutes_default_is_3(monkeypatch):
    monkeypatch.setattr(settings_module, "_load_app_state", lambda: None)
    assert settings_module.get_cheat_on_close_lead_minutes() == 3
    assert settings_module.parse_cheat_on_close_lead_minutes(3) == 3
    # n=3 with a 15:00 close is the documented 14:57 instant.
    from quantide.service.execution_clock import cheat_on_close_decision_time

    assert cheat_on_close_decision_time(3) == datetime.time(14, 57)


def test_cheat_on_close_lead_minutes_rejects_out_of_range(monkeypatch):
    monkeypatch.setattr(settings_module, "_load_app_state", lambda: None)
    for bad in (0, -1, 361, "3", 3.5, True, None):
        with pytest.raises(ValueError):
            settings_module.parse_cheat_on_close_lead_minutes(bad)
    for good in (1, 3, 5, 29, 360):
        assert settings_module.parse_cheat_on_close_lead_minutes(good) == good


def test_cheat_on_close_lead_minutes_loaded_from_app_state(db, tmp_path: Path):
    db["app_state"].upsert(
        AppState(app_home=str(tmp_path), cheat_on_close_lead_minutes=5).to_dict(),
        pk="id",
    )
    assert settings_module.get_cheat_on_close_lead_minutes() == 5


def test_cheat_on_close_lead_minutes_invalid_persisted_value_falls_back(
    monkeypatch, db, tmp_path: Path
):
    db["app_state"].upsert(
        AppState(app_home=str(tmp_path), cheat_on_close_lead_minutes=0).to_dict(),
        pk="id",
    )
    assert settings_module.get_cheat_on_close_lead_minutes() == 3


def test_legacy_cheat_on_close_time_is_ignored_not_migrated(db, tmp_path: Path):
    """D-47: the retired ``cheat_on_close_time`` string is ignored, default n=3 applies."""
    db["app_state"].upsert(AppState(app_home=str(tmp_path)).to_dict(), pk="id")
    settings = settings_module.get_settings()
    assert settings.cheat_on_close_lead_minutes == 3
    assert not hasattr(settings, "cheat_on_close_time")
    assert not hasattr(AppState(app_home=str(tmp_path)), "cheat_on_close_time")
