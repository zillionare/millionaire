"""AI assistant settings and AI studio Web entry points."""

from __future__ import annotations

import asyncio

import lxml.html
from fasthtml.common import to_xml

from quantide.service.ai_assistant import (
    AIAssistantConfig,
    AIConnectivityResult,
    load_ai_assistant_config,
    save_ai_assistant_config,
)
from quantide.service.ai_studio_store import (
    append_message,
    create_session,
    get_session,
    update_session,
)
from quantide.web.pages.ai_config_views import ai_wizard_card
from quantide.web.pages.factors_studio import (
    _code_block,
    _message_bubble,
    _thread_scroll_script,
)
from tests.e2e.support.system_settings_session import system_settings_e2e_session

FORM = {
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-4o-mini",
    "api_key": "sk-web-secret-4321",
    "timeout_seconds": "45",
    "max_repair_rounds": "2",
    "max_tool_steps": "9",
}


def test_system_ai_page_saves_and_masks_key() -> None:
    with system_settings_e2e_session() as session:
        blank = {**FORM, "model": "   "}
        rejected = session.client.post("/system/ai/save", data=blank, follow_redirects=False)
        assert rejected.status_code == 200
        assert "模型名不能为空" in rejected.text
        assert not (session.app_config_dir / "ai_assistant.json").exists()

        response = session.client.get("/system/ai/")
        assert response.status_code == 200
        assert "AI 助手配置" in response.text
        assert "测试连接并保存" in response.text
        assert "服务商预设" not in response.text

        saved = session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        assert saved.status_code == 303
        assert "sk-web-secret-4321" in (session.app_config_dir / "ai_assistant.json").read_text(
            encoding="utf-8"
        )

        rendered = session.client.get("/system/ai/?saved=1")
        assert rendered.status_code == 200
        assert "sk-web-secret-4321" not in rendered.text
        assert "sk-****4321" in rendered.text
        assert "gpt-4o-mini" in rendered.text


def test_studio_shows_inline_config_when_ai_is_not_configured() -> None:
    with system_settings_e2e_session() as session:
        rejected = session.client.post(
            "/factors/studio/config",
            data={**FORM, "model": "   "},
            follow_redirects=False,
        )
        assert rejected.status_code == 200
        assert "模型名不能为空" in rejected.text
        assert load_ai_assistant_config() is None

        response = session.client.get("/factors/studio")
        assert response.status_code == 200
        assert "AI 写因子" in response.text
        assert "保存并开始" in response.text
        assert 'name="api_key"' in response.text
        assert "sk-web-secret" not in response.text


def test_studio_starts_conversation_after_save() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        response = session.client.get("/factors/studio")
        assert response.status_code == 200
        assert "新建会话" in response.text
        assert "发送" in response.text
        assert "继续自动修复" not in response.text
        assert "sk-web-secret-4321" not in response.text


def test_studio_chat_layout_keeps_composer_outside_polled_thread() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        response = session.client.get("/factors/studio")
        assert response.status_code == 200
        tree = lxml.html.fromstring(response.text)

        thread = tree.get_element_by_id("studio-thread")
        assert thread.get("hx-trigger") == "every 2s"
        assert thread.get("hx-swap") == "innerHTML"
        assert thread.xpath(".//textarea[@name='message']") == []
        content = thread.xpath("./*[1]")[0]
        assert content.get("data-version")

        composer = tree.xpath("//textarea[@name='message']")[0]
        assert "autofocus" not in composer.attrib
        assert "composer.focus()" in response.text
        assert "event.shiftKey" in (composer.get("onkeydown") or "")
        assert "!event.shiftKey" not in (composer.get("onkeydown") or "")
        assert "scrollHeight" in (composer.get("oninput") or "")
        assert "Shift+Enter 发送" in response.text

        send = tree.xpath("//button[@aria-label='发送']")[0]
        assert send.xpath(".//svg")
        assert not send.text_content().strip()
        assert (send.get("class") or "") == "q-send-icon"
        assert "pr-11" in (composer.get("class") or "")
        assert tree.xpath("//button[contains(@class,'q-btn--primary')]") == []
        assert tree.xpath("//a[contains(@class,'q-btn--primary')]") == []

        main = tree.get_element_by_id("studio-main")
        sidebar = tree.get_element_by_id("studio-sidebar")
        siblings = [child for child in main.getparent() if isinstance(child.tag, str)]
        assert siblings.index(main) + 1 == siblings.index(sidebar)
        assert "lg:flex-row" in (main.getparent().get("class") or "")
        assert "重命名" in response.text


class _WizardRequest:
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    async def form(self) -> dict[str, str]:
        return self._data


def test_wizard_ai_save_rejects_a_blank_model(tmp_path) -> None:
    from quantide.config.paths import set_app_config_dir_override
    from quantide.web.pages.init_wizard import save_ai_assistant

    previous = set_app_config_dir_override(tmp_path / "config")
    try:
        html = to_xml(
            asyncio.run(
                save_ai_assistant(
                    _WizardRequest({"base_url": "http://127.0.0.1:9/v1", "model": " "})
                )
            )
        )
    finally:
        set_app_config_dir_override(previous)
    assert "模型名不能为空" in html


def test_studio_session_can_be_renamed() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        created = create_session("旧标题")
        session_id = str(created["session_id"])
        response = session.client.post(
            f"/factors/studio/sessions/{session_id}/rename",
            data={"title": "  新标题  "},
            follow_redirects=False,
        )
        assert response.status_code == 303
        stored = get_session(session_id)
        assert stored is not None and stored["title"] == "新标题"
        page = session.client.get(f"/factors/studio/?session_id={session_id}")
        assert "新标题" in page.text

        update_session(session_id, status="failed", active_factor_id="ai_demo")
        panel = session.client.get(f"/factors/studio/sessions/{session_id}/panel")
        # FORM 配置的是 max_repair_rounds=2，按钮文案与隐藏字段必须一致。
        assert "继续自动修复（再试 2 轮）" in panel.text
        assert "继续修复当前因子" in panel.text
        assert 'name="auto_repair_rounds"' in panel.text
        assert 'value="2"' in panel.text
        assert f"/factors/studio/sessions/{session_id}/messages" in panel.text

        # Legacy failed sessions cleared active_factor_id; recover it from cards.
        legacy = create_session("失败但已有因子")
        legacy_id = str(legacy["session_id"])
        append_message(legacy_id, "user", "写一个 20 日缩量反转因子")
        append_message(
            legacy_id,
            "assistant",
            "",
            step_cards=[
                {
                    "stage": "generate",
                    "status": "done",
                    "factor_id": "rev_20d_shrink_vol",
                }
            ],
        )
        update_session(legacy_id, status="failed")
        legacy_panel = session.client.get(f"/factors/studio/sessions/{legacy_id}/panel")
        assert "继续自动修复（再试 2 轮）" in legacy_panel.text

        # A failure before any factor was written retries the original request.
        blank = create_session("完全失败")
        blank_id = str(blank["session_id"])
        append_message(blank_id, "user", "写一个因子")
        update_session(blank_id, status="failed")
        blank_panel = session.client.get(f"/factors/studio/sessions/{blank_id}/panel")
        assert "重试本轮" in blank_panel.text
        assert "写一个因子" in blank_panel.text


def test_user_message_bubble_has_no_accent_color() -> None:
    html = to_xml(_message_bubble({"role": "user", "content": "写一个因子"}))

    assert "写一个因子" in html
    assert "bg-[#e41815]" not in html
    assert "bg-gray-100" in html


def test_code_block_keeps_an_id_and_poll_restores_open_details() -> None:
    code = to_xml(_code_block({"factor_id": "ai_momentum", "code": "x = 1"}, 2))
    assert 'id="code-ai_momentum-2"' in code
    assert to_xml(_code_block({"factor_id": "ai_momentum", "code": "x = 1"}, 3)) != code

    script = to_xml(_thread_scroll_script())
    assert "shouldSwap = false" in script
    assert "data-version" in script
    assert "openDetails" in script


def test_wizard_ai_card_is_optional_and_masked(tmp_path) -> None:
    from quantide.config.paths import set_app_config_dir_override

    previous = set_app_config_dir_override(tmp_path / "config")
    try:
        save_ai_assistant_config(
            AIAssistantConfig(
                provider_preset="deepseek",
                base_url="https://api.deepseek.com/v1",
                model="deepseek-chat",
                api_key="sk-wizard-secret-8765",
            )
        )
        html = to_xml(ai_wizard_card())
    finally:
        set_app_config_dir_override(previous)

    assert "OPTIONAL" in html
    assert "可跳过" in html
    assert "sk-****8765" in html
    assert "留空表示保持不变。" in html
    assert "自定义网关若启用了鉴权" not in html
    assert "服务商预设" not in html
    assert "sk-wizard-secret-8765" not in html
    assert "/init-wizard/ai/test" in html


def test_system_ai_test_saves_successful_probe(monkeypatch) -> None:
    def fake_probe(_config: AIAssistantConfig) -> AIConnectivityResult:
        return AIConnectivityResult(
            True,
            "ok",
            "连接成功：mock-model（Chat Completions）",
            200,
            "chat_completions",
            "mock-model",
        )

    monkeypatch.setattr("quantide.web.pages.system.ai.test_ai_connection", fake_probe)
    with system_settings_e2e_session() as session:
        response = session.client.post("/system/ai/test", data=FORM)
        assert response.status_code == 200
        assert "已自动保存" in response.text
        loaded = load_ai_assistant_config()
        assert loaded is not None
        assert loaded.model == "mock-model"
        assert loaded.api_protocol == "chat_completions"
        assert loaded.api_key == "sk-web-secret-4321"


def test_system_ai_test_does_not_save_on_failure(monkeypatch) -> None:
    def fake_probe(_config: AIAssistantConfig) -> AIConnectivityResult:
        return AIConnectivityResult(False, "auth_required", "端点要求鉴权")

    monkeypatch.setattr("quantide.web.pages.system.ai.test_ai_connection", fake_probe)
    with system_settings_e2e_session() as session:
        response = session.client.post("/system/ai/test", data=FORM)
        assert response.status_code == 200
        assert "已自动保存" not in response.text
        assert load_ai_assistant_config() is None
