"""Reusable AI assistant settings fields for wizard and system pages."""

from __future__ import annotations

import json
from typing import Any

from fasthtml.common import Button as ActionButton
from fasthtml.common import (
    Div,
    Input,
    Label,
    P,
    Script,
    Span,
)
from starlette.responses import JSONResponse

from quantide.service.ai_assistant import (
    AIAssistantPublicView,
    fetch_ai_models,
    public_view,
    redact_secrets,
)

AI_FORM_FIELDS = {
    "base_url": "base_url",
    "model": "model",
    "api_key": "api_key",
    "timeout": "timeout_seconds",
    "repair_rounds": "max_repair_rounds",
    "tool_steps": "max_tool_steps",
    "protocol": "api_protocol",
}
AI_FORM_FIELD_KEYS = (
    "base_url",
    "model",
    "api_key",
    "timeout_seconds",
    "max_repair_rounds",
    "max_tool_steps",
    "api_protocol",
)

_AI_MODELS_SCRIPT = r"""
(function () {
  if (window.aiModelComboReady) { return; }
  window.aiModelComboReady = true;

  function rootOf(el) {
    if (!el) { return null; }
    var direct = el.closest('[data-models-action]');
    if (direct) { return direct; }
    var form = el.closest('form');
    return form ? form.querySelector('[data-models-action]') : null;
  }
  function formOf(root) { return root ? root.closest('form') : null; }
  function fieldOf(root, name) {
    var form = formOf(root);
    return form ? form.querySelector('[name="' + name + '"]') : null;
  }
  function inputOf(root) { return root ? root.querySelector('input[data-ai-model-input]') : null; }
  function panelOf(root) { return root ? root.querySelector('[data-ai-model-panel]') : null; }
  function statusOf(root) { return root ? root.querySelector('[data-ai-model-status]') : null; }
  function setStatus(root, text) {
    var el = statusOf(root);
    if (el) { el.textContent = text || ''; }
  }
  function showPanel(root, visible) {
    var panel = panelOf(root);
    var input = inputOf(root);
    if (panel) { panel.classList.toggle('hidden', !visible); }
    if (input) { input.setAttribute('aria-expanded', visible ? 'true' : 'false'); }
  }
  function digest(value) {
    var hash = 2166136261;
    for (var i = 0; i < value.length; i++) {
      hash ^= value.charCodeAt(i);
      hash = Math.imul(hash, 16777619);
    }
    return (hash >>> 0).toString(16);
  }
  function cacheKey(root) {
    var base = fieldOf(root, 'base_url');
    var key = fieldOf(root, 'api_key');
    var form = formOf(root);
    var hasSaved = form && form.querySelector('[data-has-saved-key="true"]');
    return digest([
      base ? base.value.trim() : '',
      key ? key.value.trim() : '',
      hasSaved ? 'saved' : 'new'
    ].join('\u0000'));
  }
  function modelsOf(root) {
    if (!root || root.dataset.modelsKey !== cacheKey(root)) { return []; }
    try { return JSON.parse((root.dataset.models) || '[]'); } catch (err) { return []; }
  }
  function render(root, filter) {
    var panel = panelOf(root);
    if (!panel) { return; }
    var models = modelsOf(root);
    var needle = (filter || '').trim().toLowerCase();
    var matches = needle
      ? models.filter(function (model) { return model.toLowerCase().indexOf(needle) !== -1; })
      : models;
    panel.innerHTML = '';
    if (!matches.length) {
      var empty = document.createElement('div');
      empty.className = 'px-3 py-2 text-xs text-gray-500';
      empty.textContent = models.length
        ? '没有匹配的模型；可直接输入后测试'
        : '暂无模型，可手动输入模型 ID';
      panel.appendChild(empty);
      return;
    }
    matches.forEach(function (model) {
      var item = document.createElement('div');
      item.setAttribute('role', 'option');
      item.className = 'q-combo-option';
      item.textContent = model;
      item.addEventListener('mousedown', function (event) {
        event.preventDefault();
        var input = inputOf(root);
        if (input) { input.value = model; }
        showPanel(root, false);
        setStatus(root, '已选择 ' + model);
      });
      panel.appendChild(item);
    });
  }
  function abortRequest(root) {
    if (root._aiModelAbort && root._aiModelAbort.abort) {
      try { root._aiModelAbort.abort(); } catch (err) {}
    }
    root._aiModelAbort = null;
  }
  function invalidateModels(root) {
    if (!root) { return; }
    var current = cacheKey(root);
    if (root.dataset.configKey === current) { return; }
    root.dataset.configKey = current;
    root._aiModelSeq = (root._aiModelSeq || 0) + 1;
    abortRequest(root);
    if (root._aiModelKeyTimer) {
      clearTimeout(root._aiModelKeyTimer);
      root._aiModelKeyTimer = null;
    }
    delete root.dataset.models;
    delete root.dataset.modelsKey;
    delete root.dataset.loadedKey;
    delete root.dataset.loadState;
    delete root.dataset.loadingKey;
    render(root, '');
    setStatus(root, '配置已更改，请重新获取模型列表');
  }
  async function fetchModels(root, force, allowWithoutKey) {
    if (!root) { return; }
    var action = root.getAttribute('data-models-action');
    if (!action) { return; }
    var form = formOf(root);
    if (!form) { return; }
    var base = fieldOf(root, 'base_url');
    var key = fieldOf(root, 'api_key');
    var hasSaved = form.querySelector('[data-has-saved-key="true"]');
    var savedBase = key ? key.getAttribute('data-saved-base-url') : '';
    var baseValue = base ? base.value.trim() : '';
    var keyValue = key ? key.value.trim() : '';
    if (!baseValue) {
      setStatus(root, '填写 Base URL 后可拉取模型');
      return;
    }
    if (!keyValue && !hasSaved && !allowWithoutKey) {
      setStatus(root, '填写 API Key 后可拉取模型');
      return;
    }
    if (!keyValue && hasSaved && savedBase &&
        savedBase.trim().replace(/\/+$/, '') !== baseValue.replace(/\/+$/, '')) {
      setStatus(root, 'Base URL 已更改，请重新输入 API Key');
      return;
    }
    var currentKey = cacheKey(root);
    root.dataset.configKey = currentKey;
    if (!force && root.dataset.loadingKey === currentKey) { return; }
    if (!force && root.dataset.loadedKey === currentKey && root.dataset.loadState === 'ok') {
      return;
    }
    var seq = root._aiModelSeq || 0;
    var controller = null;
    if (typeof AbortController !== 'undefined') { controller = new AbortController(); }
    root._aiModelAbort = controller;
    root.dataset.loadingKey = currentKey;
    setStatus(root, '正在拉取模型列表…');
    try {
      var options = {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: { 'Accept': 'application/json' }
      };
      if (controller) { options.signal = controller.signal; }
      var response = await fetch(action, options);
      var payload = await response.json();
      if (seq !== (root._aiModelSeq || 0) || currentKey !== cacheKey(root)) { return; }
      if (payload && payload.ok && Array.isArray(payload.models)) {
        root.dataset.models = JSON.stringify(payload.models);
        root.dataset.modelsKey = currentKey;
        root.dataset.loadedKey = currentKey;
        root.dataset.loadState = 'ok';
        var input = inputOf(root);
        if (input && !input.value.trim()) {
          if (payload.models.length === 1) { input.value = payload.models[0]; }
          input.placeholder = '已加载 ' + payload.models.length + ' 个模型，可下拉选择或手动输入';
        }
        setStatus(root, '已获取 ' + payload.models.length + ' 个模型');
        render(root, '');
      } else {
        root.dataset.loadState = 'error';
        setStatus(root, (payload && payload.message) || '模型列表拉取失败，可手动输入模型 ID');
        render(root, '');
      }
    } catch (err) {
      if (seq !== (root._aiModelSeq || 0) || currentKey !== cacheKey(root)) { return; }
      if (err && err.name === 'AbortError') { return; }
      root.dataset.loadState = 'error';
      setStatus(root, '模型列表拉取失败，可手动输入模型 ID');
      render(root, '');
    } finally {
      if (seq === (root._aiModelSeq || 0) && root.dataset.loadingKey === currentKey) {
        delete root.dataset.loadingKey;
      }
      if (root._aiModelAbort === controller) { root._aiModelAbort = null; }
    }
  }
  window.aiModelOnInput = function (input) {
    var root = rootOf(input);
    if (!root) { return; }
    showPanel(root, true);
    render(root, input.value);
  };
  window.aiModelOnFocus = function (input) {
    var root = rootOf(input);
    if (!root) { return; }
    showPanel(root, true);
    render(root, '');
    fetchModels(root, false, true);
  };
  window.aiModelToggle = function (button) {
    var root = rootOf(button);
    if (!root) { return; }
    var panel = panelOf(root);
    var open = panel && panel.classList.contains('hidden');
    showPanel(root, open);
    if (open) {
      render(root, '');
      fetchModels(root, false, true);
    }
  };
  window.aiModelMaybeFetch = function (el) {
    var root = rootOf(el);
    if (!root) { return; }
    invalidateModels(root);
    fetchModels(root, false, false);
  };
  window.aiModelConfigInput = function (el) {
    var root = rootOf(el);
    if (!root) { return; }
    invalidateModels(root);
    if (root._aiModelKeyTimer) { clearTimeout(root._aiModelKeyTimer); }
    root._aiModelKeyTimer = setTimeout(function () {
      fetchModels(root, false, false);
    }, 350);
  };
  window.aiModelKeyInput = function (el) {
    var root = rootOf(el);
    if (!root) { return; }
    invalidateModels(root);
    if (root._aiModelKeyTimer) { clearTimeout(root._aiModelKeyTimer); }
    root._aiModelKeyTimer = setTimeout(function () {
      fetchModels(root, false, false);
    }, 350);
  };
  window.aiModelKeydown = function (event, input) {
    if (event.key !== 'Escape') { return; }
    var root = rootOf(input);
    if (root) { showPanel(root, false); }
  };
  document.addEventListener('click', function (event) {
    document.querySelectorAll('[data-models-action]').forEach(function (root) {
      if (!root.contains(event.target)) { showPanel(root, false); }
    });
  });
  function initAll() {
    document.querySelectorAll('[data-models-action]').forEach(function (root) {
      if (root.dataset.initialized) { return; }
      root.dataset.initialized = '1';
      root.dataset.configKey = cacheKey(root);
      fetchModels(root, false);
    });
  }
  document.addEventListener('DOMContentLoaded', initAll);
  document.addEventListener('htmx:afterSwap', initAll);
  initAll();
})();
"""


def _field(label: str, child: Any, hint: str = "") -> Div:
    return Div(
        Label(label, cls="q-label"),
        child,
        P(hint, cls="text-xs text-gray-500 mt-1") if hint else None,
        cls="mb-3",
    )


def _model_combobox(view: AIAssistantPublicView, models_action: str | None) -> Div:
    """Render an input that doubles as a searchable, fetch-backed model picker."""
    attributes: dict[str, Any] = {
        "id": "ai-model-combobox",
        "cls": "relative",
    }
    if models_action:
        attributes["data-models-action"] = models_action
    return Div(
        Div(
            Input(
                name=AI_FORM_FIELDS["model"],
                value=view.model,
                placeholder="留空自动从 /models 选择，或手动输入",
                autocomplete="off",
                cls="q-input pr-10",
                role="combobox",
                aria_autocomplete="list",
                aria_expanded="false",
                aria_controls="ai-model-options",
                data_ai_model_input="true",
                oninput="aiModelOnInput(this)",
                onfocus="aiModelOnFocus(this)",
                onkeydown="aiModelKeydown(event, this)",
            ),
            ActionButton(
                "▾",
                type="button",
                aria_label="展开模型列表",
                cls="q-combo-toggle",
                onmousedown="event.preventDefault()",
                onclick="aiModelToggle(this)",
            ),
            Div(
                id="ai-model-options",
                role="listbox",
                cls=(
                    "absolute left-0 right-0 top-full z-50 mt-1 hidden max-h-60 "
                    "overflow-auto rounded-md border border-gray-200 bg-white shadow-lg"
                ),
                data_ai_model_panel="true",
            ),
            cls="relative",
        ),
        P(
            "输入 Base URL 与 API Key 后自动拉取，也可点击箭头或直接输入模型 ID。",
            id="ai-model-status",
            cls="mt-1 text-xs text-gray-500",
            data_ai_model_status="true",
        ),
        **attributes,
    )


def ai_config_fields(
    view: AIAssistantPublicView | None = None,
    *,
    compact: bool = False,
    models_action: str | None = None,
    required_base_url: bool = True,
) -> Div:
    """Build credential-safe fields; blank key means keep the saved key."""
    resolved = view or public_view()
    key_hint = "留空表示保持不变。" if resolved.api_key_masked else ""
    return Div(
        _field(
            "Base URL",
            Input(
                name=AI_FORM_FIELDS["base_url"],
                value=resolved.base_url,
                placeholder="https://example.com/v1",
                required=required_base_url,
                cls="q-input",
                oninput="aiModelConfigInput(this)",
                onchange="aiModelMaybeFetch(this)",
                onblur="aiModelMaybeFetch(this)",
            ),
            hint="从服务端主机访问此地址，例如 LiteLLM、vLLM、One-API 或厂商兼容地址。",
        ),
        _field(
            "API Key",
            Input(
                name=AI_FORM_FIELDS["api_key"],
                type="password",
                value="",
                placeholder=resolved.api_key_masked or "可选",
                autocomplete="new-password",
                cls="q-input",
                data_has_saved_key="true" if resolved.api_key_masked else "false",
                data_saved_base_url=resolved.base_url if resolved.api_key_masked else "",
                oninput="aiModelKeyInput(this)",
                onchange="aiModelMaybeFetch(this)",
                onblur="aiModelMaybeFetch(this)",
            ),
            key_hint,
        ),
        _field(
            "模型",
            _model_combobox(resolved, models_action),
            hint="可手动输入模型 ID，或点击右侧箭头从 /models 选择。",
        ),
        Div(
            _field(
                "超时（秒）",
                Input(
                    name=AI_FORM_FIELDS["timeout"],
                    type="number",
                    min="1",
                    max="600",
                    value=str(resolved.timeout_seconds),
                    cls="q-input",
                ),
            ),
            _field(
                "最多自动修复轮次",
                Input(
                    name=AI_FORM_FIELDS["repair_rounds"],
                    type="number",
                    min="1",
                    max="10",
                    value=str(resolved.max_repair_rounds),
                    cls="q-input",
                ),
            ),
            _field(
                "单轮最多工具步数",
                Input(
                    name=AI_FORM_FIELDS["tool_steps"],
                    type="number",
                    min="1",
                    max="64",
                    value=str(resolved.max_tool_steps),
                    cls="q-input",
                ),
            ),
            cls="grid grid-cols-1 md:grid-cols-3 gap-3",
        ),
        Script(_AI_MODELS_SCRIPT),
        cls="" if compact else "space-y-1",
    )


def ai_config_card(
    *,
    action: str = "/system/ai/save",
    test_action: str | None = "/system/ai/test",
    models_action: str | None = "/system/ai/models",
    view: AIAssistantPublicView | None = None,
    optional: bool = False,
) -> Div:
    resolved = view or public_view()
    return Div(
        Div(
            Span("AI 助手配置", cls="text-base font-semibold text-gray-900"),
            Span(
                "OPTIONAL · 可跳过" if optional else "系统维护",
                cls="ml-2 rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-600",
            ),
            cls="flex items-center",
        ),
        P(
            "仅支持 OpenAI 兼容的 Chat Completions 或 Responses 协议；"
            "测试成功后自动保存。API Key 仅保存在本机配置目录（权限 0600），"
            "页面、接口与日志只显示掩码。",
            cls="mt-1 mb-3 text-sm text-gray-500",
        ),
        ai_config_fields(resolved, models_action=models_action),
        Div(
            ActionButton("保存配置", type="submit", cls="q-btn q-btn--primary"),
            ActionButton(
                "测试连接并保存",
                type="button",
                cls="q-btn ml-2",
                hx_post=test_action,
                hx_include="closest form",
                hx_target="#ai-connection-result",
                hx_swap="innerHTML",
            )
            if test_action
            else None,
            Span(id="ai-connection-result", cls="ml-3 text-sm"),
            cls="mt-3 flex items-center",
        ),
        cls="rounded-xl border border-gray-200 bg-white p-4 shadow-sm",
    )


def ai_wizard_card(models_action: str | None = "/init-wizard/ai/models") -> Div:
    """Render the optional in-wizard AI card without leaving the current step."""
    view = public_view()
    return Div(
        Div(
            Span("AI 助手配置（可选）", cls="text-base font-semibold text-gray-900"),
            Span("OPTIONAL · 可跳过", cls="ml-2 rounded-full bg-gray-100 px-2 py-0.5 text-xs"),
            cls="flex items-center",
        ),
        ai_config_fields(
            view,
            models_action=models_action,
            required_base_url=False,
        ),
        Div(
            ActionButton(
                "测试连接并保存",
                type="button",
                cls="q-btn",
                hx_post="/init-wizard/ai/test",
                hx_include="closest form",
                hx_target="#ai-wizard-result",
                hx_swap="innerHTML",
            ),
            Span("不配置 AI 可直接点击下一步跳过。", cls="ml-3 text-xs text-gray-500"),
            cls="mt-3 flex flex-wrap items-center",
        ),
        Div(id="ai-wizard-result", cls="mt-2"),
        cls="rounded-xl border border-gray-200 bg-white p-5 shadow-sm",
    )


def connectivity_result_view(result: Any, *, saved: bool = False) -> Div:
    """Render one probe result with a safe tone and stable code."""
    tone = "text-green-700" if result.ok else "text-red-600"
    icon = "✅" if result.ok else "❌"
    suffix = "；已自动保存" if saved else ""
    model = str(getattr(result, "model", "") or "")
    children: list[Any] = [f"{icon} {result.message}（{result.code}{suffix}）"]
    if result.ok and model:
        encoded = json.dumps(model).replace("</", "<\\/")
        children.append(
            Script(
                "document.querySelectorAll('input[name=\"model\"]').forEach(function (el) {"
                f"el.value = {encoded};"
                "});"
            )
        )
    return Div(*children, cls=f"text-sm {tone}")


def ai_models_response(config: Any) -> JSONResponse:
    """Return a credential-safe model catalogue payload for the Combobox."""
    result = fetch_ai_models(config)
    return JSONResponse(
        {
            "ok": result.ok,
            "models": result.models,
            "code": result.code,
            "message": result.message,
        }
    )


def ai_models_error_response(exc: object) -> JSONResponse:
    """Return a sanitized JSON error when form values cannot build a config."""
    return JSONResponse(
        {
            "ok": False,
            "models": [],
            "code": "invalid_config",
            "message": redact_secrets(str(exc)),
        }
    )


__all__ = [
    "AI_FORM_FIELD_KEYS",
    "AI_FORM_FIELDS",
    "ai_config_card",
    "ai_config_fields",
    "ai_models_error_response",
    "ai_models_response",
    "ai_wizard_card",
    "connectivity_result_view",
]
