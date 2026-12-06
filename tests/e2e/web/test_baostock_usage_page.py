"""AC-6007: BaoStock local-usage notice renders on real pages and degrades safely."""

from __future__ import annotations

import json

import pytest

from quantide.core.market_time import market_now
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.support.system_settings_session import system_settings_e2e_session

pytestmark = [pytest.mark.e2e]

REMOTE_NOTE = "BaoStock 未提供公开额度接口"


def _seed_budget(app_config_dir, used: int):
    path = app_config_dir / "baostock-budget.json"
    today = market_now().date().isoformat()
    path.write_text(json.dumps({"day": today, "used": used}), encoding="utf-8")
    return path


@pytest.mark.release_gate
def test_datasource_page_shows_local_usage_and_unknown_remote_quota():
    with system_settings_e2e_session() as session:
        _seed_budget(session.app_config_dir, used=123)

        page = session.client.get("/system/datasource/", follow_redirects=False)

        assert page.status_code == 200
        assert "本地观测" in page.text
        assert "123" in page.text
        assert REMOTE_NOTE in page.text
        assert "远端剩余预算无法展示" in page.text
        assert str(session.app_config_dir) not in page.text


@pytest.mark.release_gate
def test_datasource_page_never_500s_on_corrupt_budget_record():
    with system_settings_e2e_session() as session:
        path = session.app_config_dir / "baostock-budget.json"
        raw = '{"day": "2026-01-05", "used": '
        path.write_text(raw, encoding="utf-8")

        page = session.client.get("/system/datasource/", follow_redirects=False)

        assert page.status_code == 200
        assert "无法读取" in page.text
        assert REMOTE_NOTE in page.text
        assert raw not in page.text
        assert str(path) not in page.text


@pytest.mark.release_gate
def test_wizard_step5_all_shsz_shows_local_usage_notice():
    from tests.e2e.web.test_init_wizard_flow import _advance_to_runtime_step

    with init_wizard_e2e_session() as session:
        _seed_budget(session.app_config_dir, used=55)
        _advance_to_runtime_step(session.client, session.market_home)

        entered = session.client.get("/init-wizard/step/5")
        assert entered.status_code == 200

        switched = session.client.post(
            "/init-wizard/update-data-source",
            data={"_current_step": "5", "data_source": "baostock"},
        )
        assert switched.status_code == 200
        assert "本地观测" in switched.text
        assert "55" in switched.text
        assert REMOTE_NOTE in switched.text
        assert "远端剩余预算无法展示" in switched.text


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
        assert "无法读取" in page.text
        assert REMOTE_NOTE in page.text
        assert str(path) not in page.text
