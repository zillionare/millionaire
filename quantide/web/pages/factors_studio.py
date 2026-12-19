"""AI workshop for factors, providers and strategies with staged progress cards and safe actions."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

from fasthtml.common import (
    H1,
    A,
    Details,
    Div,
    Form,
    Input,
    NotStr,
    P,
    Script,
    Span,
    Style,
    Summary,
    Textarea,
)
from fasthtml.common import Button as ActionButton
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.service.ai_agent import (
    cancel_session,
    is_session_running,
    start_agent_round,
)
from quantide.service.ai_assistant import (
    config_from_form,
    load_ai_assistant_config,
    public_view,
    save_ai_assistant_config,
    save_successful_probe,
    test_ai_connection,
)
from quantide.service.ai_factor_tools import execute_tool
from quantide.service.ai_progress import legacy_study, retryable_wind
from quantide.service.ai_quote_selection import replacement_request
from quantide.service.ai_studio_store import (
    active_artifact,
    append_message,
    create_session,
    factor_history,
    get_session,
    latest_assistant_cards,
    list_messages,
    list_sessions,
    update_session,
)
from quantide.service.factor_tracking import save_profile, trigger_refresh
from quantide.service.quote_observation import observation
from quantide.web.application import fast_app
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.ai_config_views import (
    AI_FORM_FIELD_KEYS,
    ai_config_fields,
    ai_models_error_response,
    ai_models_response,
    connectivity_result_view,
)
from quantide.web.pages.studio_cards import card, request_content
from quantide.web.pages.studio_markdown import markdown_source, studio_markdown_assets
from quantide.web.pages.studio_provider_accept import provider_accept_panel
from quantide.web.pages.studio_quotes import observe, quote_panel, saved_quote_menu
from quantide.web.pages.studio_status import (
    phase_cell,
    status_label,
    status_text,
    step_history,
    thread_view,
    understood_requests,
)
from quantide.web.pages.studio_url_confirm import url_confirmation_panel
from quantide.web.theme import AppTheme

_STUDIO_LAYOUT = Style("""
#layout-main-content:has(> #studio-main) { padding: 0; }
#layout-sidebar:has(> #studio-sidebar) { min-height: 0; }
#studio-main, #studio-sidebar {
  height: calc(100vh - 4rem);
  height: calc(100dvh - 4rem);
  min-height: 0;
}
#studio-sidebar { overflow-y: auto; }
#studio-create-menu[open] .studio-chevron { transform: rotate(90deg); }
#studio-thread { overscroll-behavior: contain; overflow-anchor: none; }
#studio-composer { flex: none; }
#studio-composer textarea { max-height: min(180px, 30dvh); }
""")
factors_studio_app, rt = fast_app(
    hdrs=[*AppTheme.headers(), *studio_markdown_assets(), _STUDIO_LAYOUT]
)


def _layout(active_id: str = "", phase: str = "", notice: str = "") -> MainLayout:
    layout = MainLayout(title="AI工坊")
    layout.content_max_width = "max-w-[1600px]"
    layout.header_active = "AI工坊"
    layout.sidebar_content = _session_sidebar(active_id, phase, notice)
    return layout


def _configured() -> bool:
    config = load_ai_assistant_config()
    return config is not None and bool(config.base_url and config.model)


def _config_panel(error: str = "") -> Any:
    view = public_view()
    return Div(
        H1("AI工坊", cls="text-2xl font-bold text-gray-900"),
        P(
            "用自然语言描述需求，创建因子、数据源或策略。首次使用请先配置 OpenAI 兼容模型。",
            cls="mt-1 text-sm text-gray-500",
        ),
        Div(error, cls="mt-3 text-sm text-red-600") if error else None,
        Form(
            ai_config_fields(view, models_action="/factors/studio/config/models"),
            ActionButton("保存并开始", type="submit", cls="q-btn mt-3"),
            ActionButton(
                "测试连接并保存",
                type="button",
                cls="q-btn ml-2 mt-3",
                hx_post="/factors/studio/config/test",
                hx_include="closest form",
                hx_target="#studio-config-result",
                hx_swap="innerHTML",
            ),
            Span(id="studio-config-result", cls="ml-3 text-sm"),
            action="/factors/studio/config",
            method="post",
            cls="mt-5 rounded-xl border border-gray-200 bg-white p-5 shadow-sm",
        ),
        cls="max-w-2xl mx-auto py-8",
    )


def _session_actions(session_id: str, title: str, active_id: str) -> Any:
    base = f"/factors/studio/sessions/{session_id}"
    return Details(
        Summary(
            "···",
            title="重命名或删除会话",
            aria_label=f"管理会话：{title}",
            cls="absolute right-1 top-1 cursor-pointer list-none rounded px-2 hover:bg-gray-200",
        ),
        Form(
            Input(
                name="title",
                value=title,
                required=True,
                maxlength="80",
                aria_label="会话名称",
                cls="q-input w-full min-w-0 text-sm",
            ),
            ActionButton("重命名", type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
            action=base + "/rename",
            method="post",
            cls="mt-2 flex items-center gap-1",
        ),
        Form(
            Input(type="hidden", name="active_id", value=active_id),
            ActionButton(
                "删除会话",
                type="submit",
                name="confirm",
                value=session_id,
                cls="q-btn q-btn--sm q-btn--outline-brand",
            ),
            data_title=title,
            onsubmit=(
                "return window.confirm('删除会话「' + this.dataset.title + '」？\\n' + "
                "'对话和过程记录无法恢复。已保存的因子、策略、数据源和独立报告会保留。');"
            ),
            action=base + "/delete",
            method="post",
            cls="mt-2 flex justify-end",
        ),
        name="studio-session-actions",
    )


def _create_menu() -> Any:
    return Details(
        Summary(
            "＋ 创建会话",
            Span("›", cls="studio-chevron text-lg text-gray-500", aria_hidden="true"),
            cls="flex cursor-pointer items-center justify-between text-sm font-medium",
        ),
        Form(
            *[
                ActionButton(
                    label,
                    name="kind",
                    value=kind,
                    type="submit",
                    title=f"新建{label}会话",
                    cls="q-btn q-btn--sm q-btn--ghost",
                )
                for kind, label in _ARTIFACT_LABELS.items()
            ],
            action="/factors/studio/sessions",
            method="post",
            cls="mt-2 flex flex-col items-start gap-1 pl-3",
        ),
        id="studio-create-menu",
        onkeydown="if(event.key==='Escape'){this.open=false;this.querySelector('summary').focus();}",
    )


def _session_row(item: dict[str, Any], active_id: str, phase: str) -> Div:
    session_id = str(item["session_id"])
    title = str(item.get("title") or "未命名会话")
    active = session_id == active_id
    kind = _ARTIFACT_LABELS.get(_kind_of(item), "因子")
    return Div(
        A(
            Div(title, cls="truncate pr-7 text-sm font-medium"),
            Div(
                Span(f"{kind} ·"),
                status_label(item, phase if active else status_text(item, [])),
                cls="mt-0.5 flex flex-wrap items-center gap-1 text-xs text-gray-500",
            ),
            href=f"/factors/studio/?session_id={session_id}",
            cls="block",
            title=title,
            aria_current="page" if active else None,
        ),
        _session_actions(session_id, title, active_id),
        cls=(
            "relative rounded-lg border px-3 py-2 "
            + (
                "border-gray-400 bg-gray-100"
                if active
                else "border-gray-100 bg-white hover:bg-gray-50"
            )
        ),
    )


def _session_sidebar(active_id: str, phase: str, notice: str) -> Any:
    sessions = list_sessions()
    if active_id and not any(item["session_id"] == active_id for item in sessions):
        active = get_session(active_id)
        if active:
            sessions.insert(0, active)
    rows = [_session_row(item, active_id, phase) for item in sessions]
    configured = _configured()
    return Div(
        Div(
            _create_menu() if configured else P("请先配置 AI 助手。", cls="text-sm text-gray-500"),
            P(notice, role="alert", cls="mt-2 text-xs text-gray-700") if notice else None,
            cls="border-b border-gray-100 pb-3",
        ),
        Div(*rows, cls="mt-3 flex-1 space-y-2 overflow-y-auto")
        if rows
        else P("暂无会话。", cls="mt-3 text-sm text-gray-500"),
        saved_quote_menu() if configured else None,
        A(
            "管理 AI 助手配置",
            href="/system/ai",
            cls=(
                "mt-4 block border-t border-gray-100 pt-3 text-xs text-gray-500 hover:text-gray-900"
            ),
        ),
        cls="flex w-full flex-col p-4",
        id="studio-sidebar",
    )


def _message_bubble(message: dict[str, Any]) -> Any:
    role = message.get("role")
    content = str(message.get("content") or "").strip()
    if not content:
        return None
    if role == "user":
        return Div(
            Div("你", cls="text-right text-xs text-gray-500 mb-1", style="text-align:right"),
            Div(
                request_content(content),
                cls="rounded-xl border border-gray-200 bg-gray-100 px-4 py-3 text-sm text-gray-900",
            ),
            cls="ml-auto max-w-3xl",
        )
    if role == "assistant":
        return Div(
            Div("AI", cls="text-xs text-gray-500 mb-1"),
            Div(
                markdown_source(content),
                cls="rounded-xl bg-white px-4 py-3 text-sm text-gray-800 shadow-sm",
            ),
            cls="max-w-3xl",
        )
    return None


def _wind_retry(session_id: str, factor_id: str) -> Any:
    from quantide.config.factor_plugin_budget import effective_factor_plugin_memory_mb

    return Div(
        P(
            f"当前插件内存上限 {effective_factor_plugin_memory_mb()} MiB。"
            "按当前设置重跑一次，保留原代码，风洞通过后再做 IC 研究。",
            cls="text-sm text-gray-600",
        ),
        Form(
            Input(type="hidden", name="retry_wind", value=factor_id),
            ActionButton("重新运行风洞", type="submit", cls="q-btn q-btn--sm", style="width:auto"),
            action=f"/factors/studio/sessions/{session_id}/messages",
            method="post",
            cls="mt-2",
        ),
        cls="mt-4 rounded-lg border p-4",
    )


def _last_user_content(messages: list[dict[str, Any]]) -> str:
    """Return the newest user request so a failed round can be retried verbatim."""
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content") or "").strip()
    return ""


def _quote_handoff(session: dict[str, Any], messages: list[dict[str, Any]]) -> Any:
    from quantide.service.ai_provider_context import REALTIME_GUIDANCE, realtime_request

    if realtime_request(messages):
        return Div(
            markdown_source(REALTIME_GUIDANCE) if session.get("status") == "failed" else None,
            Form(
                Input(type="hidden", name="kind", value="quote_provider"),
                ActionButton(
                    "新建实时行情源会话", type="submit", cls="q-btn q-btn--sm q-btn--ghost"
                ),
                action="/factors/studio/sessions",
                method="post",
            ),
            cls="mt-3 text-sm",
        )
    return None


def _continue_repair(
    session: dict[str, Any],
    cards: list[dict[str, Any]],
    running: bool,
    messages: list[dict[str, Any]],
) -> Any:
    """Offer one-click recovery after a failed or errored session."""
    session_id = str(session["session_id"])
    if running or legacy_study(cards):
        return None
    kind = _kind_of(session)
    name = _ARTIFACT_LABELS[kind]
    factor_id = str(session.get("active_factor_id") or "")
    if kind == "data_provider" and (handoff := _quote_handoff(session, messages)) is not None:
        return handoff
    if kind == "factor":
        factor_id, wind = factor_history(messages, factor_id)
        if factor_id and retryable_wind(wind):
            return _wind_retry(session_id, factor_id)
        if wind and wind.get("status_text") == "PASS":
            return None
    return _repair_form(session, cards, messages, name, factor_id)


def _repair_form(
    session: dict[str, Any],
    cards: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    name: str,
    factor_id: str,
) -> Any:
    session_id = str(session["session_id"])
    failed = str(session.get("status") or "") == "failed" or any(
        card.get("stage") == "error" for card in cards
    )
    if not failed:
        return None
    if factor_id:
        rounds = max(1, int(public_view().max_repair_rounds))
        prompt = "上一轮未通过。可带着当前代码和最近一次风洞诊断继续修，无需重新描述需求。"
        message = f"请根据最近的 first_difference 和诊断，继续修复当前{name}并重新运行风洞。"
        label = f"继续自动修复（再试 {rounds} 轮）"
        extra = Input(type="hidden", name="auto_repair_rounds", value=str(rounds))
    else:
        message = _last_user_content(messages)
        if not message:
            return None
        prompt = f"上一轮没有产出可修复的{name}。可以直接重试同一需求。"
        label = "重试本轮"
        extra = None
    return Div(
        P(prompt, cls="text-sm text-gray-600"),
        Form(
            Input(type="hidden", name="message", value=message),
            extra,
            ActionButton(label, type="submit", cls="q-btn q-btn--sm mt-2", style="width:auto"),
            action=f"/factors/studio/sessions/{session_id}/messages",
            method="post",
        ),
        cls="mt-4 rounded-xl border border-gray-200 bg-gray-50 p-4",
    )


def _step_cards(cards: list[dict[str, Any]], key: str, artifact: str, busy: bool) -> Any:
    cards = [item for item in cards if item.get("stage") != "understand"]
    if not cards:
        return None
    items = step_history(cards)
    body = Div(
        *[card(item, key, artifact, i) for i, item in enumerate(items)], cls="mt-4 space-y-3"
    )
    if not busy:
        return body
    return Details(
        Summary("本轮已执行的步骤", cls="cursor-pointer text-xs text-gray-600"),
        body,
        id="studio-completed-steps",
        cls="mt-4",
    )


def _conversation_flow(session: dict[str, Any], factor_id: str, running: bool) -> Any:
    messages = session["messages"]
    understood = understood_requests(messages)
    cards = session["cards"]
    # Only the latest snapshot may offer actions on the current artifact. Render it
    # at the message that produced it, before that message's answer, not after the chat.
    owner = next(
        (
            i
            for i in reversed(range(len(messages)))
            if messages[i]["role"] == "assistant" and messages[i].get("step_cards")
        ),
        None,
    )
    items = []
    for index, row in enumerate(messages):
        if index == owner and cards:
            items.append(_step_cards(cards, session["session_id"], factor_id, running))
        if (bubble := _message_bubble(row)) is not None:
            items.append(bubble)
        if index in understood:
            items.append(
                Div("理解需求 · 已完成", cls="text-xs text-gray-500", data_step="understand")
            )
    if not items:
        return _empty_session_hint(_kind_of(session))
    return Div(*items, cls="mt-4 space-y-4")


def _conversation_content(session: dict[str, Any], sidebar_version: str = "") -> Any:
    session_id = str(session["session_id"])
    messages, cards, status = session["messages"], session["cards"], session["phase"]
    factor_id = active_artifact(session, messages)
    running = status.endswith("中")
    quote_version, quote_view = quote_panel(session)
    last_message_id = str(messages[-1].get("message_id") or "") if messages else ""
    version = (
        f"{session.get('updated_at') or ''}:{len(messages)}:{last_message_id}:"
        f"{status}:{factor_id}:{sidebar_version}:{quote_version}"
    )
    return Div(
        Div(
            Div(
                H1(
                    str(session.get("title") or _KIND_TITLES[_kind_of(session)]),
                    cls="break-words text-xl font-bold",
                ),
                Span(
                    f"状态：{status}"
                    + (
                        f" · 当前{_ARTIFACT_LABELS[_kind_of(session)]} {factor_id}"
                        if factor_id
                        else ""
                    ),
                    cls="text-xs text-gray-500",
                ),
                cls="flex flex-wrap items-baseline gap-2",
            ),
            Form(
                ActionButton("停止", type="submit", cls="q-btn"),
                action=f"/factors/studio/sessions/{session_id}/cancel",
                method="post",
                cls="inline-flex flex-shrink-0",
            )
            if running
            else None,
            cls="flex items-start justify-between gap-3",
        ),
        _conversation_flow(session, factor_id, running),
        phase_cell(status, cards),
        P("风洞已通过，IC 研究已完成。上次仅模型总结超时，无需修复因子。", cls="mt-3 text-sm")
        if legacy_study(cards)
        else None,
        _continue_repair(session, cards, running, messages),
        provider_accept_panel(session, cards, running),
        url_confirmation_panel(session),
        quote_view,
        cls="pb-2",
        data_version=version,
    )


def _send_icon() -> Any:
    return NotStr(
        '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M12 19V5"></path><path d="m5 12 7-7 7 7"></path>'
        "</svg>"
    )


def _composer(session_id: str, kind: str = "factor") -> Div:
    return Div(
        Form(
            Textarea(
                name="message",
                rows="1",
                placeholder=_KIND_COMPOSER_HINTS.get(kind, _KIND_COMPOSER_HINTS["factor"]),
                autocomplete="off",
                required=True,
                cls=(
                    "block max-h-[180px] min-h-[44px] w-full resize-none overflow-y-auto "
                    "rounded-lg border border-gray-200 bg-white py-2.5 pl-3 pr-11 text-sm "
                    "leading-6 text-gray-900 outline-none placeholder:text-gray-400 "
                    "focus:border-gray-400 focus:ring-2 focus:ring-gray-100"
                ),
                oninput=(
                    "this.style.height='auto';"
                    "this.style.height=Math.min(this.scrollHeight,180)+'px';"
                ),
                onkeydown=(
                    "if(event.key==='Enter'&&event.shiftKey&&!event.isComposing){"
                    "event.preventDefault();this.form.requestSubmit();}"
                ),
            ),
            ActionButton(
                _send_icon(),
                type="submit",
                aria_label="发送",
                title="发送",
                cls="q-send-icon",
            ),
            action=f"/factors/studio/sessions/{session_id}/messages"
            if session_id
            else "/factors/studio/sessions",
            method="post",
            cls="relative",
        ),
        P("Shift+Enter 发送 · Enter 换行", cls="mt-1 text-right text-xs text-gray-400"),
        id="studio-composer",
        cls="border-t border-gray-200 bg-white px-5 py-2",
    )


def _thread_scroll_script() -> Script:
    return Script(
        """
(function () {
  var thread = document.getElementById('studio-thread');
  if (!thread || thread.dataset.scrollReady === '1') return;
  thread.dataset.scrollReady = '1';
  thread.dataset.stick = '1';
  var openDetails = [];
  var size = new ResizeObserver(function () {
    if (thread.dataset.stick === '1') thread.scrollTop = thread.scrollHeight;
  });
  size.observe(thread);
  size.observe(thread.firstElementChild);
  thread.addEventListener('htmx:beforeCleanupElement', function (event) {
    if (event.detail.elt === thread) size.disconnect();
  });
  function versionOf(html) {
    try {
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var root = doc.body.firstElementChild;
      return root ? root.getAttribute('data-version') : null;
    } catch (error) {
      return null;
    }
  }
  thread.addEventListener('scroll', function () {
    var near = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 80;
    thread.dataset.stick = near ? '1' : '0';
  });
  document.body.addEventListener('htmx:beforeSwap', function (event) {
    var target = event.detail.target;
    if (!target || target.id !== 'studio-thread') return;
    var responseText = event.detail.xhr.responseText || '';
    var oldVersion = target.firstElementChild &&
      target.firstElementChild.getAttribute('data-version');
    var newVersion = versionOf(responseText);
    if (newVersion && oldVersion && newVersion === oldVersion) {
      event.detail.shouldSwap = false;
      return;
    }
    if (responseText === target.innerHTML) {
      event.detail.shouldSwap = false;
      return;
    }
    size.unobserve(target.firstElementChild);
    openDetails = Array.prototype.filter.call(
      target.querySelectorAll('details'),
      function (item) { return item.open && item.id; }
    ).map(function (item) { return item.id; });
  });
  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail.target;
    if (!target || target.id !== 'studio-thread') return;
    size.observe(target.firstElementChild);
    if (openDetails.length) {
      target.querySelectorAll('details').forEach(function (item) {
        if (item.id && openDetails.indexOf(item.id) !== -1) item.open = true;
      });
      openDetails = [];
    }
    if (target.dataset.stick !== '0') target.scrollTop = target.scrollHeight;
  });
  thread.scrollTop = thread.scrollHeight;
})();
"""
    )


def _composer_autofocus_script() -> Script:
    """Focus the composer on a fresh page load without using the autofocus attribute."""
    return Script(
        """
(function () {
  var composer = document.querySelector('#studio-main textarea[name="message"]');
  if (composer) composer.focus();
})();
"""
    )


def _conversation(session: dict[str, Any]) -> Any:
    session_id = str(session["session_id"])
    return Div(
        Div(
            _conversation_content(session),
            id="studio-thread",
            hx_get=f"/factors/studio/sessions/{session_id}/panel" if session_id else None,
            hx_trigger="every 2s" if session_id else None,
            hx_preserve="true",
            hx_swap="innerHTML",
            cls="min-h-0 flex-1 overflow-y-auto px-5 py-5",
        ),
        _composer(session_id, _kind_of(session)),
        _thread_scroll_script(),
        _composer_autofocus_script(),
        cls="flex flex-col overflow-hidden bg-gray-50",
        id="studio-main",
    )


#: Session title per artifact kind; also the "new session" default.
_KIND_TITLES = {
    "factor": "新的 AI 因子会话",
    "data_provider": "新的 AI 历史数据源会话",
    "quote_provider": "新的 AI 实时行情源会话",
    "strategy": "新的 AI 策略会话",
}
_KIND_COMPOSER_HINTS = {
    "factor": "描述因子想法，例如：写一个 20 日缩量反转因子，并按证券分组计算",
    "data_provider": (
        "请直接粘贴公开的官方文档网址或 GitHub 仓库网址，"
        "例如公开财经数据文档或开源数据仓库主页。"
        "提交后页面会先请你确认，确认前不会读取网页；请勿发送密码或密钥。"
    ),
    "quote_provider": (
        "可提供公开的行情接口文档网址或 GitHub 仓库网址，也可描述替换需求。"
        "提交网址后需先在页面确认再读取；请勿发送密钥。"
    ),
    "strategy": "描述策略，例如：写一个 30 分钟放量突破策略，只做已闭合 bar",
}
_EMPTY_SESSION_HINTS = {
    "factor": "输入需求开始。",
    "strategy": "输入需求开始。",
    "data_provider": (
        "请直接提供公开的官方文档网址或 GitHub 仓库网址（例如公开财经数据文档或开源数据仓库主页），"
        "我会根据文档接入历史数据源。提交网址后，页面会先弹出安全确认，"
        "确认前不会读取网页内容；请勿发送密码或密钥。"
    ),
    "quote_provider": (
        "可提供公开的行情接口文档网址或 GitHub 仓库网址，也可以直接说明替换需求。"
        "提交网址后，需要先在页面确认再读取；请勿发送密钥。"
    ),
}
_ARTIFACT_LABELS = {
    "factor": "因子",
    "data_provider": "历史数据源",
    "quote_provider": "实时行情源",
    "strategy": "策略",
}


def _kind_of(session: dict[str, Any] | None) -> str:
    return str((session or {}).get("artifact_kind") or "factor")


def _empty_session_hint(kind: str) -> Any:
    text = _EMPTY_SESSION_HINTS.get(kind, _EMPTY_SESSION_HINTS["factor"])
    return P(text, cls="mt-4 text-sm text-gray-500")


def _active_session(req: Request) -> dict[str, Any]:
    session_id = str(req.query_params.get("session_id") or "").strip()
    session = get_session(session_id) if session_id else None
    kind = str(req.query_params.get("kind") or "").strip()
    if session is None and kind in _KIND_TITLES:
        # "新建数据源/策略会话" links carry the kind; the kind is fixed at creation.
        session = create_session(_KIND_TITLES[kind], artifact_kind=kind)
    if session is None:
        sessions = list_sessions()
        session = get_session(str(sessions[0]["session_id"])) if sessions else None
    if session is None:
        # A blank composer must not recreate a session after the last one is deleted.
        session = {"session_id": "", "artifact_kind": "factor", "title": _KIND_TITLES["factor"]}
    return session


@rt("/")
def index(req: Request) -> Any:
    session = thread_view(_active_session(req)) if _configured() else None
    notice = ""
    if req.query_params.get("notice") == "busy":
        notice = "该会话仍在工作。请先停止 AI 或暂停一日观察，再删除。"
    layout = _layout(session["session_id"], session["phase"], notice) if session else _layout()
    layout.set_main_block(_conversation(session) if session else _config_panel())
    return layout.render(req)


@rt("/config", methods=["POST"])
async def save_config(req: Request) -> Any:
    form = await req.form()
    values = {key: form.get(key) for key in AI_FORM_FIELD_KEYS}
    try:
        save_ai_assistant_config(config_from_form(values, existing=load_ai_assistant_config()))
    except Exception as exc:
        panel = _config_panel(str(exc))
        layout = _layout()
        layout.set_main_block(lambda: panel)
        return layout.render(req)
    return RedirectResponse("/factors/studio/", status_code=303)


@rt("/config/test", methods=["POST"])
async def test_config(req: Request) -> Any:
    form = await req.form()
    values = {key: form.get(key) for key in AI_FORM_FIELD_KEYS}
    try:
        config = config_from_form(values, existing=load_ai_assistant_config())
        result = test_ai_connection(config)
        saved = save_successful_probe(config, result) if result.ok else None
    except Exception as exc:
        return Div(f"配置无效：{exc}", cls="text-sm text-red-600")
    return connectivity_result_view(result, saved=saved is not None)


@rt("/config/models", methods=["POST"])
async def list_config_models(req: Request) -> Any:
    form = await req.form()
    values = {key: form.get(key) for key in AI_FORM_FIELD_KEYS}
    try:
        config = config_from_form(values, existing=load_ai_assistant_config())
    except Exception as exc:
        return ai_models_error_response(exc)
    return ai_models_response(config)


@rt("/sessions", methods=["POST"])
async def new_session(req: Request) -> RedirectResponse:
    form = await req.form()
    kind = str(form.get("kind") or "factor")
    if kind not in _KIND_TITLES:
        return RedirectResponse("/factors/studio/", status_code=303)
    message = str(form.get("message") or "").strip()
    if replacement_request(message):
        kind = "quote_provider"
    session = create_session(_KIND_TITLES[kind], artifact_kind=kind)
    if message and _configured():
        start_agent_round(session["session_id"], message)
    return RedirectResponse(f"/factors/studio/?session_id={session['session_id']}", status_code=303)


@rt("/quotes/reopen", methods=["POST"])
async def reopen_quote(req: Request) -> RedirectResponse:
    form = await req.form()
    key = observation.reopen(str(form.get("provider_id") or ""))
    return RedirectResponse(f"/factors/studio/?session_id={key}", status_code=303)


@rt("/sessions/{session_id}/delete", methods=["POST"])
async def remove_session(session_id: str, req: Request) -> RedirectResponse:
    form = await req.form()
    active = str(form.get("active_id") or "")
    target = "/factors/studio/"
    if active and active != session_id and get_session(active):
        target += f"?session_id={active}"
    if form.get("confirm") == session_id and get_session(session_id):
        if not observation.delete_if_idle(session_id):
            target = f"/factors/studio/?session_id={session_id}&notice=busy"
    return RedirectResponse(target, status_code=303)


@rt("/sessions/{session_id}/rename", methods=["POST"])
async def rename_session(session_id: str, req: Request) -> RedirectResponse:
    form = await req.form()
    title = str(form.get("title") or "").strip()[:80]
    if title and get_session(session_id) is not None:
        update_session(session_id, title=title)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


def _message_target(session: dict[str, Any], text: str) -> str:
    """Keep tools, history and artifacts isolated when changing workshops."""
    if _kind_of(session) != "quote_provider" and replacement_request(text):
        session = create_session("实时行情替代方案", artifact_kind="quote_provider")
    return str(session["session_id"])


def _dispatch_text(session: dict[str, Any], text: str, override: int | None) -> str:
    from quantide.service.ai_url_gate import queue_confirmation

    target_id = _message_target(session, text)
    target = get_session(target_id)
    kind = str((target or {}).get("artifact_kind") or "")
    if not target or not queue_confirmation(target_id, kind, text):
        start_agent_round(target_id, text, auto_repair_rounds=override)
    return target_id


@rt("/sessions/{session_id}/messages", methods=["POST"])
async def post_message(req: Request, session_id: str) -> RedirectResponse:
    form = await req.form()
    text = str(form.get("message") or "").strip()
    rounds = str(form.get("auto_repair_rounds") or "").strip()
    override = int(rounds) if rounds.isdigit() and int(rounds) > 0 else None
    session = get_session(session_id)
    retry = str(form.get("retry_wind") or "")
    if not session or not _configured():
        return RedirectResponse("/factors/studio/", status_code=303)
    if retry and _kind_of(session) == "factor":
        target, wind = factor_history(
            list_messages(session_id), str(session.get("active_factor_id") or "")
        )
        if target == retry and retryable_wind(wind) and not is_session_running(session_id):
            start_agent_round(session_id, "按当前预算重新运行风洞，不改写因子。", retry_wind=True)
    elif text:
        session_id = _dispatch_text(session, text, override)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


@rt("/sessions/{session_id}/panel")
def session_panel(session_id: str) -> Any:
    session = get_session(session_id)
    if session is None:
        return Div("会话不存在。", cls="text-sm text-red-600")
    session = thread_view(session)
    # Reuse the existing poll. Swap only the status spans, never the rename forms or composer.
    updates = []
    versions = []
    sessions = list_sessions()
    if not any(item["session_id"] == session_id for item in sessions):
        sessions.append(session)
    for item in sessions:
        key = str(item["session_id"])
        text = session["phase"] if key == session_id else status_text(item, [])
        versions.append(f"{key}:{text}:{item.get('updated_at')}")
        updates.append(status_label(item, text, refresh=True))
    version = hashlib.sha256("|".join(versions).encode()).hexdigest()[:16]
    return _conversation_content(session, version), *updates


@rt("/sessions/{session_id}/observation", methods=["POST"])
async def observe_quotes(session_id: str, req: Request) -> RedirectResponse:
    return await observe(session_id, req)


@rt("/sessions/{session_id}/cancel", methods=["POST"])
async def cancel(session_id: str) -> RedirectResponse:
    cancel_session(session_id)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


def _action_factor(session: dict[str, Any] | None) -> str:
    if not session or _kind_of(session) != "factor":
        return ""
    return str(
        session.get("active_factor_id")
        or legacy_study(latest_assistant_cards(str(session["session_id"])))
    )


@rt("/sessions/{session_id}/actions/track", methods=["POST"])
async def action_track(session_id: str) -> RedirectResponse:
    session = get_session(session_id)
    factor_id = _action_factor(session)
    if factor_id:
        save_profile(
            factor_id,
            lookback="3y",
            primary_holding_days=5,
            comparison_holding_days=[1, 3, 5],
            price_field="open",
            enabled=True,
        )
        trigger_refresh(factor_id)
        append_message(session_id, "assistant", f"已开启 {factor_id} 的每日自动跟踪。")
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


@rt("/sessions/{session_id}/actions/preset", methods=["POST"])
async def action_preset(session_id: str, req: Request) -> RedirectResponse:
    session = get_session(session_id)
    factor_id = _action_factor(session)
    if factor_id:
        preset_id = f"ai_{factor_id}"[:64]
        form = await req.form()
        arguments: dict[str, Any] = {
            "preset_id": preset_id,
            "name": f"AI 因子 {factor_id}",
            "add_factor_id": factor_id,
            "label_kind": "raw_return",
        }
        for key in ("baseline_preset_id", "start", "end"):
            value = str(form.get(key) or "").strip()
            if value:
                arguments[key] = value
        result = await asyncio.to_thread(execute_tool, "save_preset_and_run_ablation", arguments)
        append_message(
            session_id,
            "assistant",
            "已保存因子组合。",
            step_cards=[
                {
                    "stage": "preset",
                    "status": "done" if result.get("ok") else "failed",
                    "title": "保存因子组合与消融回测",
                    **result,
                }
            ],
        )
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


def _confirm_urls(session_id: str, req: Request, action: str) -> str:
    from quantide.service import source_url_confirm as confirm

    session = get_session(session_id)
    if not session:
        return ""
    if action == "diagnose":
        return confirm.diagnose_pending(session_id)
    if action == "reject":
        confirm.reject_pending(session_id)
        update_session(session_id, status="cancelled")
        append_message(session_id, "assistant", "已中止：没有读取该网址，也未生成或修改数据源。")
        return "rejected"
    message, _ = confirm.approve_pending(session_id)
    if message and _configured() and not is_session_running(session_id):
        start_agent_round(session_id, message, resume=True)
    return "approved"


@rt("/sessions/{session_id}/provider/accept-differences", methods=["POST"])
async def accept_provider_differences_route(session_id: str, req: Request) -> Any:
    from quantide.web.pages.studio_provider_accept import accept_differences_response

    return await accept_differences_response(session_id, req)


@rt("/sessions/{session_id}/url-confirm/{action}", methods=["POST"])
async def url_confirm_action(session_id: str, action: str, req: Request) -> RedirectResponse:
    if action in {"approve", "reject", "diagnose"}:
        await asyncio.to_thread(_confirm_urls, session_id, req, action)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


def _provider_accept_panel_for_test(
    session: dict[str, Any], cards: list[dict[str, Any]], running: bool
) -> Any:
    """Test seam re-exporting the provider minor-difference accept panel."""
    return provider_accept_panel(session, cards, running)


__all__ = ["factors_studio_app"]
