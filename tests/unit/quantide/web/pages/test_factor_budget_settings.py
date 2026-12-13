"""Administrators persist the factor-plugin memory ceiling and reach it from diagnostics."""

from __future__ import annotations

from quantide.config.factor_plugin_budget import DEFAULT_FACTOR_PLUGIN_MEMORY_MB
from quantide.service.ai_cards import study_card, wind_card
from quantide.web.pages.studio_cards import card as _card
from tests.e2e.support.system_settings_session import system_settings_e2e_session


def test_factor_budget_page_saves_the_ceiling() -> None:
    with system_settings_e2e_session() as session:
        response = session.client.get("/system/factor-budget/", follow_redirects=True)
        assert response.status_code == 200
        assert "外部因子插件内存上限" in response.text
        assert 'id="factor-plugin-memory"' in response.text
        assert 'name="factor_plugin_memory_mb"' in response.text
        # The default is the documented 4096 MiB, not the old 512 MiB.
        assert f'value="{DEFAULT_FACTOR_PLUGIN_MEMORY_MB}"' in response.text
        assert DEFAULT_FACTOR_PLUGIN_MEMORY_MB == 4096

        saved = session.client.post(
            "/system/factor-budget/save",
            data={"factor_plugin_memory_mb": "6144"},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert (session.app_config_dir / "factor-plugin-budget.json").read_text(
            encoding="utf-8"
        ).strip() == '{\n  "memory_mb": 6144\n}'

        rendered = session.client.get("/system/factor-budget/?saved=1")
        assert "已保存" in rendered.text
        assert 'value="6144"' in rendered.text


def test_factor_budget_page_rejects_an_out_of_range_value() -> None:
    with system_settings_e2e_session() as session:
        rejected = session.client.post(
            "/system/factor-budget/save",
            data={"factor_plugin_memory_mb": "128"},
            follow_redirects=False,
        )
        assert rejected.status_code == 200
        assert "256..65536" in rejected.text
        assert not (session.app_config_dir / "factor-plugin-budget.json").exists()


def test_navigation_lists_the_budget_page() -> None:
    from quantide.web.layouts.main import SYSTEM_MAINTENANCE_MENU

    urls = {
        child["url"] for group in SYSTEM_MAINTENANCE_MENU for child in group.get("children", [])
    }
    assert "/system/factor-budget" in urls


def _budget_html(stage: str) -> str:
    payload = {
        "status": "INCONCLUSIVE",
        "budget_limited": True,
        "diagnostics": [
            {
                "code": "plugin.contract",
                "message": "执行预算不足，本次未能完成该项检查：插件计算超过内存预算",
                "details": {"category": "resource_budget", "resource": "memory"},
            }
        ],
    }
    if stage == "study":
        payload = {
            "ok": False,
            "code": "resource_budget",
            "resource": "memory",
            "message": "研究窗口超出执行/数据预算，未产生统计结论（非插件代码缺陷）",
        }
    card = wind_card(payload, {}) if stage == "wind" else study_card(payload, {})
    return str(_card(card, "s", "f"))


def test_memory_budget_failure_links_to_the_setting_from_the_workshop_card() -> None:
    html = _budget_html("wind")
    assert "插件内存预算不足，不是公式错误" in html
    assert "/system/factor-budget/#factor-plugin-memory" in html


def test_memory_budget_study_failure_links_to_the_setting() -> None:
    html = _budget_html("study")
    assert "插件内存预算不足" in html
    assert "/system/factor-budget/#factor-plugin-memory" in html


def test_a_time_budget_failure_does_not_point_at_the_memory_setting() -> None:
    payload = {
        "status": "INCONCLUSIVE",
        "diagnostics": [
            {
                "code": "plugin.contract",
                "message": "插件计算超过 15s 时间预算",
                "details": {"category": "resource_budget", "resource": "time"},
            }
        ],
    }
    html = str(_card(wind_card(payload, {}), "s", "f"))
    assert "/system/factor-budget" not in html
