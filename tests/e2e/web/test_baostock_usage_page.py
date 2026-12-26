"""AC-6007: BaoStock local-usage notice renders on real pages and degrades safely."""

from __future__ import annotations

import json

import pytest

from quantide.core.market_time import market_now
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.support.system_settings_session import system_settings_e2e_session

pytestmark = [pytest.mark.e2e]

REMOTE_NOTE = "BaoStock 未提供公开额度接口"


def _seed_budget(app_config_dir, used: int, blocked_until: str = ""):
    path = app_config_dir / "baostock-budget.json"
    today = market_now().date().isoformat()
    payload = {"day": today, "used": used}
    if blocked_until:
        payload["blocked_until"] = blocked_until
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.release_gate
def test_datasource_page_hides_usage_when_normal_and_shows_when_throttled():
    import datetime

    with system_settings_e2e_session() as session:
        _seed_budget(session.app_config_dir, used=123)

        page = session.client.get("/system/datasource/", follow_redirects=False)

        assert page.status_code == 200
        assert "本地观测" not in page.text
        assert "BaoStock 限流诊断" not in page.text
        assert str(session.app_config_dir) not in page.text

        future = (market_now() + datetime.timedelta(hours=2)).replace(microsecond=0).isoformat()
        _seed_budget(session.app_config_dir, used=123, blocked_until=future)
        throttled = session.client.get("/system/datasource/", follow_redirects=False)

        assert throttled.status_code == 200
        assert "BaoStock 限流诊断" in throttled.text
        assert "123" in throttled.text
        assert future in throttled.text
        assert str(session.app_config_dir) not in throttled.text


@pytest.mark.release_gate
def test_datasource_page_never_500s_on_corrupt_budget_record():
    with system_settings_e2e_session() as session:
        path = session.app_config_dir / "baostock-budget.json"
        raw = '{"day": "2026-01-05", "used": '
        path.write_text(raw, encoding="utf-8")

        page = session.client.get("/system/datasource/", follow_redirects=False)

        assert page.status_code == 200
        assert "BaoStock 限流诊断" not in page.text
        assert raw not in page.text
        assert str(path) not in page.text


WIZARD_FRIENDLY_HINT = (
    "Tushare 访问密钥"
)


@pytest.mark.release_gate
def test_wizard_step5_shows_friendly_minute30_hint_and_comparison_link():
    from tests.e2e.web.test_init_wizard_flow import _advance_to_runtime_step

    with init_wizard_e2e_session() as session:
        _seed_budget(session.app_config_dir, used=55)
        _advance_to_runtime_step(session.client, session.market_home)

        entered = session.client.get("/init-wizard/step/5")
        assert entered.status_code == 200
        assert WIZARD_FRIENDLY_HINT in entered.text
        assert "数据源差异" in entered.text
        assert "本地观测" not in entered.text

        switched = session.client.post(
            "/init-wizard/update-data-source",
            data={"_current_step": "5", "data_source": "baostock"},
        )
        assert switched.status_code == 200
        assert WIZARD_FRIENDLY_HINT in switched.text


@pytest.mark.release_gate
def test_wizard_step5_corrupt_budget_record_is_not_fatal():
    from tests.e2e.web.test_init_wizard_flow import _advance_to_runtime_step

    with init_wizard_e2e_session() as session:
        path = session.app_config_dir / "baostock-budget.json"
        raw = "[]"
        path.write_text(raw, encoding="utf-8")
        _advance_to_runtime_step(session.client, session.market_home)

        page = session.client.get("/init-wizard/step/5")
        assert page.status_code == 200
        assert WIZARD_FRIENDLY_HINT in page.text
        assert str(path) not in page.text


def test_admin_verifies_confirmed_ban_once_without_downloading(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import baostock
    from quantide.data.fetchers.baostock_minute import BaostockMinuteFetcher

    login = Mock(return_value=SimpleNamespace(error_code="0", error_msg=""))
    monkeypatch.setattr(baostock, "login", login)
    monkeypatch.setattr(baostock, "logout", lambda: None)
    with system_settings_e2e_session() as session:
        store = BaostockMinuteFetcher()._budget
        store.freeze(blacklisted=True)
        action = "/system/datasource/baostock/verify"
        page = session.client.get("/system/datasource/")
        assert action in page.text and "我已确认官方解除限制" in page.text
        form = {"probe": store.status()["blacklist_id"]}
        session.client.post(action, data=form)
        login.assert_not_called()
        form["confirmed"] = "yes"
        with monkeypatch.context() as mp:
            mp.setattr("quantide.web.pages.system._auth.is_admin", lambda req: False)
            assert session.client.post(action, data=form).status_code == 403
        login.assert_not_called()
        response = session.client.post(action, data=form)
        assert "BaoStock 登录成功" in response.text
        assert f'action="{action}"' not in response.text
        assert "我已确认官方解除限制" not in response.text
        assert not store.status()["blacklist_id"]
        session.client.post(action, data=form)
        login.assert_called_once_with()
