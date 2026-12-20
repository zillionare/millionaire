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
from quantide.web.pages.factors_studio import _message_bubble, _thread_scroll_script
from quantide.web.pages.studio_cards import code_block as _code_block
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
        assert "AI工坊" in response.text
        assert "保存并开始" in response.text
        assert 'name="api_key"' in response.text
        assert "sk-web-secret" not in response.text


def test_studio_starts_conversation_after_save() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        response = session.client.get("/factors/studio")
        assert response.status_code == 200
        assert "新建因子会话" in response.text
        assert "发送" in response.text
        assert "继续自动修复" not in response.text
        assert "sk-web-secret-4321" not in response.text


def test_studio_chat_layout_keeps_composer_outside_polled_thread() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        create_session("已有会话")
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
        assert sidebar.getparent().get("id") == "layout-sidebar"
        assert sidebar.xpath("ancestor::aside/following-sibling::main[@id='layout-main-content']")
        assert not main.xpath(".//*[@id='studio-sidebar']")
        assert not sidebar.xpath(".//a[@href='/factors/']")
        assert sidebar.xpath(".//a[@aria-current='page']")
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
    assert "q-btn q-btn--primary" not in html
    tree = lxml.html.fromstring(html)
    base_input = tree.xpath('//input[@name="base_url"]')[0]
    assert "required" not in base_input.attrib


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


def test_ai_fields_put_base_url_then_api_key_then_model_and_render_a_combobox() -> None:
    from quantide.web.pages.ai_config_views import ai_config_fields

    html = to_xml(ai_config_fields())
    base = html.index('name="base_url"')
    key = html.index('name="api_key"')
    model = html.index('name="model"')
    timeout = html.index('name="timeout_seconds"')

    assert base < key < model < timeout
    assert 'role="combobox"' in html
    assert 'aria-autocomplete="list"' in html
    assert 'data-ai-model-input="true"' in html
    assert 'data-ai-model-panel="true"' in html
    assert 'data-ai-model-status="true"' in html
    assert 'class="q-combo-toggle"' in html
    assert 'onmousedown="event.preventDefault()"' in html
    assert "aiModelKeyInput(this)" in html
    assert "createElement('div')" in html
    assert "createElement('button')" not in html
    assert "item.type = 'button'" not in html
    assert "item.className = 'q-combo-option'" in html
    assert "正在拉取模型列表" in html

    tree = lxml.html.fromstring(html)
    base_input = tree.xpath('//input[@name="base_url"]')[0]
    assert "required" in base_input.attrib


def test_wizard_ai_models_route_returns_models_without_echoing_the_key(monkeypatch) -> None:
    import json

    from quantide.service.ai_assistant import AIAssistantConfig, AIModelsResult
    from quantide.web.pages import init_wizard as init_wizard_page

    class _Request:
        async def form(self):
            return {"base_url": "https://api.example.com/v1", "api_key": "sk-route-secret"}

    monkeypatch.setattr(
        init_wizard_page,
        "_ai_config_from_form",
        lambda _form: AIAssistantConfig(
            base_url="https://api.example.com/v1", model="m", api_key="sk-route-secret"
        ),
    )
    monkeypatch.setattr(
        init_wizard_page,
        "fetch_ai_models",
        lambda _config: AIModelsResult(True, "ok", "已获取 2 个模型。", ["m1", "m2"]),
    )

    response = asyncio.run(init_wizard_page.list_wizard_ai_models(_Request()))
    payload = json.loads(response.body)

    assert payload == {
        "ok": True,
        "models": ["m1", "m2"],
        "code": "ok",
        "message": "已获取 2 个模型。",
    }
    assert "sk-route-secret" not in response.body.decode()


def test_system_and_studio_model_routes_share_the_safe_catalogue(monkeypatch) -> None:
    from quantide.service.ai_assistant import AIModelsResult

    calls = []

    def fake_fetch(config):
        calls.append(config)
        return AIModelsResult(True, "ok", "已获取 1 个模型。", ["mock-model"])

    monkeypatch.setattr("quantide.web.pages.ai_config_views.fetch_ai_models", fake_fetch)
    with system_settings_e2e_session() as session:
        system = session.client.post("/system/ai/models", data=FORM)
        studio = session.client.post("/factors/studio/config/models", data=FORM)

    assert system.status_code == 200
    assert studio.status_code == 200
    assert system.json()["models"] == ["mock-model"]
    assert studio.json()["models"] == ["mock-model"]
    assert "sk-web-secret-4321" not in system.text
    assert "sk-web-secret-4321" not in studio.text
    assert len(calls) == 2


def test_all_ai_form_builders_reuse_a_key_only_for_the_same_url(monkeypatch) -> None:
    from quantide.service.ai_assistant import config_from_form
    from quantide.web.pages import init_wizard as init_wizard_page
    from quantide.web.pages.system import ai as system_ai

    existing = AIAssistantConfig(
        base_url="https://old.example.com/v1",
        model="old-model",
        api_key="sk-old-secret",
    )
    monkeypatch.setattr(system_ai, "load_ai_assistant_config", lambda: existing)
    monkeypatch.setattr(init_wizard_page, "load_ai_assistant_config", lambda: existing)

    same = {"base_url": "https://old.example.com/v1/", "model": "m", "api_key": ""}
    changed = {"base_url": "https://new.example.com/v1", "model": "m", "api_key": ""}

    assert system_ai._config_from_form(same).api_key == "sk-old-secret"
    assert init_wizard_page._ai_config_from_form(same).api_key == "sk-old-secret"
    assert config_from_form(same, existing=existing).api_key == "sk-old-secret"

    assert system_ai._config_from_form(changed).api_key == ""
    assert init_wizard_page._ai_config_from_form(changed).api_key == ""
    assert config_from_form(changed, existing=existing).api_key == ""


def test_wizard_pre_init_model_probe_does_not_forward_saved_key_to_new_url(monkeypatch) -> None:
    from quantide.service.ai_assistant import AIModelsResult
    from quantide.web.pages import init_wizard as init_wizard_page

    existing = AIAssistantConfig(
        base_url="https://old.example.com/v1",
        model="old-model",
        api_key="sk-old-secret",
    )
    seen: list[AIAssistantConfig] = []
    monkeypatch.setattr(init_wizard_page, "load_ai_assistant_config", lambda: existing)
    monkeypatch.setattr(
        init_wizard_page,
        "fetch_ai_models",
        lambda config: seen.append(config) or AIModelsResult(True, "ok", "ok", ["m"]),
    )

    class _Request:
        async def form(self):
            return {"base_url": "https://new.example.com/v1", "api_key": ""}

    asyncio.run(init_wizard_page.list_wizard_ai_models(_Request()))

    assert seen[0].base_url == "https://new.example.com/v1"
    assert seen[0].api_key == ""


def test_system_and_studio_model_routes_do_not_reuse_key_for_new_url(monkeypatch) -> None:
    from quantide.service.ai_assistant import AIModelsResult

    calls: list[AIAssistantConfig] = []

    def fake_fetch(config):
        calls.append(config)
        return AIModelsResult(True, "ok", "已获取 1 个模型。", ["mock-model"])

    monkeypatch.setattr("quantide.web.pages.ai_config_views.fetch_ai_models", fake_fetch)
    with system_settings_e2e_session() as session:
        save_ai_assistant_config(
            AIAssistantConfig(
                base_url="https://old.example.com/v1",
                model="old-model",
                api_key="sk-old-secret",
            )
        )
        data = {**FORM, "base_url": "https://new.example.com/v1", "api_key": ""}
        system = session.client.post("/system/ai/models", data=data)
        studio = session.client.post("/factors/studio/config/models", data=data)

    assert system.status_code == 200
    assert studio.status_code == 200
    assert [config.api_key for config in calls] == ["", ""]
    assert "sk-old-secret" not in system.text
    assert "sk-old-secret" not in studio.text


def test_wizard_ai_models_route_redacts_invalid_config_errors(monkeypatch) -> None:
    import json

    from quantide.web.pages import init_wizard as init_wizard_page

    class _Request:
        async def form(self):
            return {"base_url": "", "api_key": "sk-leaked-secret"}

    def _raise(_form):
        raise ValueError("bad sk-leaked-secret")

    monkeypatch.setattr(init_wizard_page, "_ai_config_from_form", _raise)

    response = asyncio.run(init_wizard_page.list_wizard_ai_models(_Request()))
    payload = json.loads(response.body)

    assert payload["ok"] is False
    assert payload["code"] == "invalid_config"
    assert "sk-leaked-secret" not in payload["message"]
    assert "sk-****cret" in payload["message"]


def test_design_system_uses_monochrome_combobox_and_form_controls() -> None:
    from pathlib import Path

    css = (
        Path(__file__).resolve().parents[4] / "quantide/web/templates/design-system.css.tmpl"
    ).read_text(encoding="utf-8")

    assert ".q-combo-option" in css
    assert "background: transparent !important" in css
    assert 'input[type="radio"]:checked' in css
    assert 'input[type="radio"]:checked:focus' in css
    assert 'input[type="radio"]:active,' not in css
    assert "--pico-border-color: var(--fg) !important" in css
    assert 'input[type="checkbox"]:checked' in css
    assert 'input[type="checkbox"]:checked:focus' in css
    assert 'input[type="checkbox"]:active,' not in css
    assert "#0172ad" not in css


def test_design_system_tab_button_overrides_pico_defaults() -> None:
    """PicoCSS 会给 button 蓝底/边框，因子 Tab 必须用 !important 覆盖。"""
    from pathlib import Path

    css = (
        Path(__file__).resolve().parents[4] / "quantide/web/templates/design-system.css.tmpl"
    ).read_text(encoding="utf-8")

    assert "button.q-tab {" in css
    assert "button.q-tab:hover {" in css
    assert 'button.q-tab[aria-selected="true"] {' in css
    tab_block = css.split("button.q-tab {", 1)[1].split("}", 1)[0]
    assert "background: transparent !important" in tab_block
    assert "border: 0 !important" in tab_block
    assert "border-bottom: 2px solid transparent !important" in tab_block
    assert "box-shadow: none !important" in tab_block
    assert "color: var(--fg-muted) !important" in tab_block


def test_studio_offers_the_four_artifact_kinds() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        response = session.client.get("/factors/studio")
        menu = lxml.html.fromstring(response.text).get_element_by_id("studio-create-menu")
        assert menu.tag == "details" and "open" not in menu.attrib
        assert menu.xpath("normalize-space(./summary/text()[1])") == "＋ 创建会话"
        assert menu.xpath("./form/button[@name='kind']/@value") == [
            "factor", "data_provider", "quote_provider", "strategy",
        ]
        assert "新建历史数据源会话" in response.text
        assert "新建实时行情源会话" in response.text
        assert "新建策略会话" in response.text


def test_studio_kind_query_creates_a_session_of_that_kind() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        for kind, label in (("data_provider", "历史数据源"), ("quote_provider", "实时行情源"), ("strategy", "策略")):
            response = session.client.get(f"/factors/studio/?kind={kind}")
            assert response.status_code == 200
            assert f"当前{label}" in response.text or f"新的 AI {label}会话" in response.text
            assert "sk-web-secret-4321" not in response.text
        assert "非法工作台类型" not in response.text


def test_studio_ignores_an_unknown_kind_query() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        response = session.client.get("/factors/studio/?kind=portfolio")
        assert response.status_code == 200
        assert "sk-web-secret-4321" not in response.text


def test_workshop_is_a_top_level_destination_and_keeps_session_kinds():
    with system_settings_e2e_session() as session:
        client = session.client
        factor = lxml.html.fromstring(client.get("/factors/").text)
        header = factor.xpath("//header//a")
        labels = [link.text_content().strip() for link in header]
        start = labels.index("因子")
        assert labels[start : start + 3] == ["因子", "策略", "AI工坊"]
        studio = header[start + 2]
        assert studio.get("href") == "/factors/studio/" and not studio.get("hx-get")
        assert not factor.xpath("//aside//a[contains(@href, '/factors/studio')]")
        assert "AI 写因子" not in factor.text_content()
        client.post("/system/ai/save", data=FORM)
        for kind in ("factor", "data_provider", "quote_provider", "strategy"):
            created = client.post(
                "/factors/studio/sessions", data={"kind": kind}, follow_redirects=False
            )
            assert created.status_code == 303
            url = created.headers["location"]
            assert get_session(url.split("session_id=")[1])["artifact_kind"] == kind
            page = lxml.html.fromstring(client.get(url).text)
            assert page.xpath(
                "//header//a[normalize-space()='AI工坊' and contains(@class,'border-primary')]"
            )
            assert page.xpath("//aside//a[@aria-current='page']/@href") == [url]
        fragment = client.get(url, headers={"HX-Request": "true"})
        tree = lxml.html.fromstring(fragment.text)
        assert tree.xpath("//aside[@hx-swap-oob='true']//*[@id='studio-sidebar']")


def test_empty_provider_sessions_prompt_for_public_docs_or_github_urls() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        for kind, label in (("data_provider", "历史数据源"), ("quote_provider", "实时行情源")):
            created = session.client.post(
                "/factors/studio/sessions", data={"kind": kind}, follow_redirects=False
            )
            url = created.headers["location"]
            tree = lxml.html.fromstring(session.client.get(url).text)
            thread = tree.get_element_by_id("studio-thread")
            text = thread.text_content()
            assert "公开" in text and "文档" in text
            assert "GitHub" in text and "网址" in text
            assert "确认" in text and "密钥" in text
            placeholder = tree.xpath("//textarea[@name='message']/@placeholder")[0]
            assert "GitHub" in placeholder and "网址" in placeholder
            assert "AkShare" not in text and "akfamily" not in text.lower()
            assert "AkShare" not in placeholder and "akfamily" not in placeholder.lower()
            if kind == "data_provider":
                assert "本地 CSV" not in placeholder and "从本地 CSV" not in text
                assert "确认前不会读取" in text


def test_provider_accept_button_is_ghost_and_hidden_once_accepted(tmp_path, monkeypatch) -> None:
    from quantide.config.paths import set_app_config_dir_override
    from quantide.service import provider_service
    from quantide.web.pages.factors_studio import _provider_accept_panel_for_test

    previous = set_app_config_dir_override(tmp_path)
    try:
        session = {
            "session_id": "s1",
            "artifact_kind": "data_provider",
            "active_factor_id": "ai_st",
        }
        cards = [
            {
                "stage": "wind_tunnel",
                "status": "failed",
                "provider_id": "ai_st",
                "status_text": "FAIL",
                "minor_only": True,
                "difference_summary": {
                    "diff_count": 3,
                    "rows_compared": 1000,
                    "diff_ratio": 0.003,
                    "fields": {"volume": {"count": 3, "max_rel_diff": 0.00002}},
                },
            }
        ]
        monkeypatch.setattr(
            provider_service,
            "list_providers_isolated",
            lambda *_a, **_k: {"providers": [{"provider_id": "ai_st", "status": "FAIL"}]},
        )
        panel = _provider_accept_panel_for_test(session, cards, False)
        html = to_xml(panel)
        assert "接受轻微差异并注册" in html
        assert "q-btn q-btn--sm q-btn--ghost" in html
        assert "3 行" in html and "0.0020%" in html
        assert "/factors/studio/sessions/s1/provider/accept-differences" in html

        monkeypatch.setattr(
            provider_service,
            "list_providers_isolated",
            lambda *_a, **_k: {"providers": [{"provider_id": "ai_st", "status": "ACCEPTED"}]},
        )
        assert _provider_accept_panel_for_test(session, cards, False) is None
    finally:
        set_app_config_dir_override(previous)


def test_provider_connect_panel_offers_immediate_or_defer_with_warnings_and_blocker(
    tmp_path, monkeypatch
) -> None:
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.datasets.provider_coverage import ST_WARNING_MISSING
    from quantide.service import provider_service, provider_switch
    from quantide.web.pages.factors_studio import _provider_connect_panel_for_test

    previous = set_app_config_dir_override(tmp_path)
    try:
        session = {
            "session_id": "s1",
            "artifact_kind": "data_provider",
            "active_factor_id": "ai_st",
        }
        monkeypatch.setattr(
            provider_service,
            "list_providers_isolated",
            lambda *_a, **_k: {
                "providers": [{"provider_id": "ai_st", "status": "PASS"}]
            },
        )
        monkeypatch.setattr(provider_switch, "latest_switch", lambda *_a, **_k: None)
        monkeypatch.setattr(
            provider_switch,
            "preview_provider",
            lambda *_a, **_k: {
                "status": "ok",
                "coverage": {
                    "approved": True,
                    "warning_texts": [ST_WARNING_MISSING],
                },
                "factor": {"ok": True, "assets": []},
            },
        )
        panel = _provider_connect_panel_for_test(session, [], False)
        html = to_xml(panel)
        assert "立即接入" in html and "稍后切换" in html
        assert "回测无法排除 ST，策略与实际投资行为可能不一致" in html
        assert "q-btn q-btn--sm q-btn--ghost" in html
        assert "onsubmit=" in html
        assert "/factors/studio/sessions/s1/provider/connect" in html
        assert "/factors/studio/sessions/s1/provider/defer" in html

        monkeypatch.setattr(
            provider_switch,
            "preview_provider",
            lambda *_a, **_k: {
                "status": "ok",
                "coverage": {
                    "approved": False,
                    "blocking_reasons": ["缺少必需数据集 calendar"],
                    "warning_texts": [],
                },
                "factor": {"ok": True, "assets": []},
            },
        )
        blocked = to_xml(_provider_connect_panel_for_test(session, [], False))
        assert "不能接入" in blocked and "缺少必需数据集 calendar" in blocked
        assert "/provider/connect" not in blocked
        assert "/provider/defer" in blocked

        monkeypatch.setattr(
            provider_switch,
            "latest_switch",
            lambda *_a, **_k: {"status": "deferred"},
        )
        assert _provider_connect_panel_for_test(session, [], False) is None

        monkeypatch.setattr(
            provider_switch,
            "latest_switch",
            lambda *_a, **_k: {"status": "succeeded"},
        )
        assert _provider_connect_panel_for_test(session, [], False) is None

        monkeypatch.setattr(
            provider_service,
            "list_providers_isolated",
            lambda *_a, **_k: {
                "providers": [{"provider_id": "ai_st", "status": "FAIL"}]
            },
        )
        assert _provider_connect_panel_for_test(session, [], False) is None
    finally:
        set_app_config_dir_override(previous)


def test_provider_connect_and_defer_routes_report_in_chat(monkeypatch) -> None:
    from quantide.service import provider_switch
    from quantide.service.ai_studio_store import list_messages

    with system_settings_e2e_session() as session:
        created = create_session("数据源", artifact_kind="data_provider")
        sid = str(created["session_id"])
        append_message(sid, "user", "接入数据源")
        append_message(
            sid,
            "assistant",
            "",
            step_cards=[{"stage": "register", "provider_id": "ai_st", "status": "passed"}],
        )
        update_session(sid, status="completed", active_factor_id="ai_st")

        def _connect(provider_id, **_kwargs):
            assert provider_id == "ai_st"
            return {
                "status": "succeeded",
                "enabled_keys": ["bars:1d|SH|1d"],
                "factor_rebase": {
                    "assets": [{"asset": "600000.SH", "multiplier": 2.0}],
                },
                "coverage": {"warning_texts": ["回测无法排除 ST，策略与实际投资行为可能不一致"]},
                "sync_task": {"task_id": "task-1", "launched": True},
            }

        monkeypatch.setattr(provider_switch, "connect_provider", _connect)
        monkeypatch.setattr(provider_switch, "clear_preview_cache", lambda: None)
        response = session.client.post(
            f"/factors/studio/sessions/{sid}/provider/connect",
            follow_redirects=False,
        )
        assert response.status_code == 303
        content = str(list_messages(sid)[-1]["content"])
        assert "已接入 ai_st" in content and "复权因子" in content
        assert "task-1" in content and "回测无法排除 ST" in content

        response = session.client.post(
            f"/factors/studio/sessions/{sid}/provider/defer",
            follow_redirects=False,
        )
        assert response.status_code == 303
        deferred = str(list_messages(sid)[-1]["content"])
        assert "稍后切换" in deferred and "自定义数据源" in deferred
        assert provider_switch.latest_switch("ai_st")["status"] == "deferred"


def test_provider_connect_route_denies_non_admin_without_writing() -> None:
    import asyncio

    from quantide.service.ai_studio_store import list_messages
    from quantide.web.pages import studio_provider_connect

    class _Req:
        scope: dict = {}

    with system_settings_e2e_session():
        created = create_session("数据源", artifact_kind="data_provider")
        sid = str(created["session_id"])
        append_message(sid, "user", "接入数据源")
        response = asyncio.run(studio_provider_connect.connect_response(sid, _Req()))
        assert response.status_code == 403
        messages = list_messages(sid)
        assert all("已接入" not in str(row.get("content") or "") for row in messages)


def test_provider_connect_route_reports_provider_error_in_chat(monkeypatch) -> None:
    from quantide.service import provider_switch
    from quantide.service.ai_studio_store import list_messages

    with system_settings_e2e_session() as session:
        created = create_session("数据源", artifact_kind="data_provider")
        sid = str(created["session_id"])
        append_message(sid, "user", "接入数据源")
        append_message(
            sid,
            "assistant",
            "",
            step_cards=[{"stage": "register", "provider_id": "ai_st", "status": "passed"}],
        )
        update_session(sid, status="completed", active_factor_id="ai_st")
        monkeypatch.setattr(
            provider_switch,
            "connect_provider",
            lambda *_a, **_k: {
                "status": "failed",
                "error": "缺少必需数据集 calendar",
                "rolled_back": True,
            },
        )
        monkeypatch.setattr(provider_switch, "clear_preview_cache", lambda: None)
        response = session.client.post(
            f"/factors/studio/sessions/{sid}/provider/connect",
            follow_redirects=False,
        )
        assert response.status_code == 303
        content = str(list_messages(sid)[-1]["content"])
        assert "接入失败" in content and "缺少必需数据集 calendar" in content
        assert "已回滚" in content


def test_provider_accept_route_requires_admin_and_records_confirmation(tmp_path, monkeypatch) -> None:
    from quantide.service import provider_service
    from quantide.service.ai_studio_store import list_messages
    from quantide.web.pages import studio_provider_accept

    class _Outcome:
        report = type(
            "R",
            (),
            {
                "checks": [
                    type(
                        "C",
                        (),
                        {
                            "layer": "L2",
                            "status": type("S", (), {"value": "FAIL"})(),
                            "details": {"difference_summary": {"diff_count": 4}},
                        },
                    )()
                ]
            },
        )()

    with system_settings_e2e_session() as session:
        created = create_session("数据源", artifact_kind="data_provider")
        sid = str(created["session_id"])
        append_message(sid, "user", "接入数据源")
        append_message(
            sid,
            "assistant",
            "",
            step_cards=[{"stage": "wind_tunnel", "provider_id": "ai_st", "minor_only": True}],
        )
        update_session(sid, status="completed")
        monkeypatch.setattr(
            provider_service,
            "accept_provider_differences",
            lambda provider_id, **_kwargs: _Outcome(),
        )
        response = session.client.post(
            f"/factors/studio/sessions/{sid}/provider/accept-differences",
            follow_redirects=False,
        )
        assert response.status_code == 303
        messages = list_messages(sid)
        assert "已确认接受 ai_st" in str(messages[-1]["content"])
        assert "4 行差异" in str(messages[-1]["content"])


def test_provider_accept_route_reports_provider_error_in_chat(tmp_path, monkeypatch) -> None:
    from quantide.data.datasets.errors import ProviderError
    from quantide.service import provider_service
    from quantide.service.ai_studio_store import create_session, list_messages

    with system_settings_e2e_session() as session:
        created = create_session("数据源", artifact_kind="data_provider")
        sid = str(created["session_id"])
        append_message(sid, "user", "接入数据源")
        append_message(
            sid,
            "assistant",
            "",
            step_cards=[{"stage": "wind_tunnel", "provider_id": "ai_st", "minor_only": True}],
        )
        update_session(sid, status="completed")
        monkeypatch.setattr(
            provider_service,
            "accept_provider_differences",
            lambda provider_id, **_kwargs: (_ for _ in ()).throw(
                ProviderError("差异不止轻微取整，不能接受")
            ),
        )
        response = session.client.post(
            f"/factors/studio/sessions/{sid}/provider/accept-differences",
            follow_redirects=False,
        )
        assert response.status_code == 303
        messages = list_messages(sid)
        assert "接受失败" in str(messages[-1]["content"])
        assert "轻微取整" in str(messages[-1]["content"])


def test_provider_accept_route_denies_non_admin_without_writing(tmp_path) -> None:
    import asyncio

    from quantide.service.ai_studio_store import list_messages
    from quantide.web.pages import studio_provider_accept

    class _Req:
        scope: dict = {}

    with system_settings_e2e_session() as session:
        created = create_session("数据源", artifact_kind="data_provider")
        sid = str(created["session_id"])
        append_message(sid, "user", "接入数据源")
        req = _Req()
        response = asyncio.run(studio_provider_accept.accept_differences_response(sid, req))
        assert response.status_code == 403
        messages = list_messages(sid)
        assert all("已确认接受" not in str(row.get("content") or "") for row in messages)
