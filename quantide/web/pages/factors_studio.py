"""Web AI factor studio with staged progress cards and safe actions."""

from __future__ import annotations

import asyncio
from typing import Any

from fasthtml.common import (
    H1,
    H2,
    A,
    Details,
    Div,
    Form,
    Input,
    NotStr,
    P,
    Script,
    Span,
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
from quantide.service.ai_studio_store import (
    append_message,
    create_session,
    get_session,
    latest_assistant_cards,
    latest_factor_id,
    list_messages,
    list_sessions,
    update_session,
)
from quantide.service.factor_tracking import save_profile, trigger_refresh
from quantide.web.application import fast_app
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.ai_config_views import (
    AI_FORM_FIELD_KEYS,
    ai_config_fields,
    ai_models_error_response,
    ai_models_response,
    connectivity_result_view,
)
from quantide.web.pages.factors import _factor_menu
from quantide.web.pages.studio_cards import card
from quantide.web.pages.studio_markdown import markdown_source, studio_markdown_assets
from quantide.web.theme import AppTheme

factors_studio_app, rt = fast_app(hdrs=[*AppTheme.headers(), *studio_markdown_assets()])


def _layout(title: str, active: str = "/factors/studio") -> MainLayout:
    layout = MainLayout(title=title)
    layout.content_max_width = "max-w-[1600px]"
    layout.header_active = "因子"
    layout.sidebar_menu = _factor_menu(active)
    layout.set_sidebar_active(active)
    return layout


def _configured() -> bool:
    config = load_ai_assistant_config()
    return config is not None and bool(config.base_url and config.model)


def _config_panel(error: str = "") -> Any:
    view = public_view()
    return Div(
        H1("AI 写因子", cls="text-2xl font-bold text-gray-900"),
        P(
            "用自然语言描述因子想法，AI 会写代码、自动过风洞并在失败时修复。"
            "首次使用请先配置 OpenAI 兼容模型。",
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


def _session_row(item: dict[str, Any], active_id: str) -> Div:
    session_id = str(item["session_id"])
    title = str(item.get("title") or "未命名会话")
    active = session_id == active_id
    return Div(
        A(
            Div(title, cls="truncate text-sm font-medium"),
            Div(
                f"{item.get('status') or 'idle'} · {str(item.get('updated_at') or '')[:16]}",
                cls="mt-0.5 text-xs text-gray-500",
            ),
            href=f"/factors/studio/?session_id={session_id}",
            cls="block",
        ),
        Details(
            Summary(
                "重命名",
                cls="mt-1 cursor-pointer text-xs text-gray-400 hover:text-gray-900",
            ),
            Form(
                Input(
                    name="title",
                    value=title,
                    required=True,
                    maxlength="80",
                    cls="q-input mt-1 text-sm",
                ),
                ActionButton("保存", type="submit", cls="q-btn mt-1 text-xs"),
                action=f"/factors/studio/sessions/{session_id}/rename",
                method="post",
                cls="mt-1",
            ),
            cls="mt-1",
        ),
        cls=(
            "rounded-lg border px-3 py-2 "
            + (
                "border-gray-400 bg-gray-100"
                if active
                else "border-gray-100 bg-white hover:bg-gray-50"
            )
        ),
    )


def _session_sidebar(active_id: str) -> Any:
    sessions = list_sessions()
    rows = [_session_row(item, active_id) for item in sessions]
    return Div(
        Div(
            H2("会话", cls="text-sm font-semibold text-gray-700"),
            Form(
                ActionButton("＋ 新建会话", type="submit", cls="q-btn w-full"),
                action="/factors/studio/sessions",
                method="post",
                cls="mt-3",
            ),
            Div(
                A(
                    "＋ 新建数据源会话",
                    href="/factors/studio/?kind=data_provider",
                    cls="q-btn mt-2 block w-full text-center",
                ),
                A(
                    "＋ 新建策略会话",
                    href="/factors/studio/?kind=strategy",
                    cls="q-btn mt-2 block w-full text-center",
                ),
                cls="mt-2",
            ),
            cls="border-b border-gray-100 pb-3",
        ),
        Div(*rows, cls="mt-3 flex-1 space-y-2 overflow-y-auto")
        if rows
        else P("暂无会话。", cls="mt-3 text-sm text-gray-500"),
        A(
            "管理 AI 助手配置",
            href="/system/ai",
            cls=(
                "mt-4 block border-t border-gray-100 pt-3 text-xs text-gray-500 hover:text-gray-900"
            ),
        ),
        cls=(
            "flex w-full flex-col rounded-xl border border-gray-100 bg-white p-4 shadow-sm "
            "lg:w-72 lg:flex-shrink-0 lg:h-[calc(100vh-10rem)]"
        ),
        id="studio-sidebar",
    )


def _message_bubble(message: dict[str, Any]) -> Any:
    role = message.get("role")
    content = str(message.get("content") or "").strip()
    if not content:
        return None
    if role == "user":
        return Div(
            Div("你", cls="text-xs text-gray-500 mb-1"),
            Div(
                content,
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


_CONTINUE_REPAIR_MESSAGE = (
    "请根据上一次风洞失败的 first_difference 和诊断，继续修复当前因子并重新运行风洞体检。"
)


def _last_user_content(session_id: str) -> str:
    """Return the newest user request so a failed round can be retried verbatim."""
    for message in reversed(list_messages(session_id)):
        if message.get("role") == "user":
            return str(message.get("content") or "").strip()
    return ""


def _continue_repair(session: dict[str, Any], cards: list[dict[str, Any]], running: bool) -> Any:
    """Offer one-click recovery after a failed or errored session."""
    session_id = str(session["session_id"])
    factor_id = str(session.get("active_factor_id") or "") or latest_factor_id(session_id)
    failed = str(session.get("status") or "") == "failed" or any(
        card.get("stage") == "error" for card in cards
    )
    if running or not failed:
        return None
    if factor_id:
        rounds = max(1, int(public_view().max_repair_rounds))
        prompt = "上一轮未通过。可带着当前代码和最近一次风洞诊断继续修，无需重新描述需求。"
        message = _CONTINUE_REPAIR_MESSAGE
        label = f"继续自动修复（再试 {rounds} 轮）"
        extra = Input(type="hidden", name="auto_repair_rounds", value=str(rounds))
    else:
        message = _last_user_content(session_id)
        if not message:
            return None
        prompt = "上一轮没有产出可修复的因子。可以直接重试同一需求。"
        label = "重试本轮"
        extra = None
    return Div(
        P(prompt, cls="text-sm text-gray-600"),
        Form(
            Input(type="hidden", name="message", value=message),
            extra,
            ActionButton(label, type="submit", cls="q-btn mt-2"),
            action=f"/factors/studio/sessions/{session_id}/messages",
            method="post",
        ),
        cls="mt-4 rounded-xl border border-gray-200 bg-gray-50 p-4",
    )


def _conversation_content(session: dict[str, Any]) -> Any:
    session_id = str(session["session_id"])
    factor_id = str(session.get("active_factor_id") or "")
    messages = list_messages(session_id)
    cards = latest_assistant_cards(session_id)
    bubbles = [item for item in (_message_bubble(row) for row in messages) if item is not None]
    running = is_session_running(session_id) or session.get("status") in {"running", "cancelling"}
    last_message_id = str(messages[-1].get("message_id") or "") if messages else ""
    version = (
        f"{session.get('updated_at') or ''}:{len(messages)}:{last_message_id}:"
        f"{session.get('status') or ''}:{factor_id}"
    )
    return Div(
        Div(
            Div(
                H1(
                    str(session.get("title") or _KIND_TITLES[_kind_of(session)]),
                    cls="break-words text-xl font-bold",
                ),
                Span(
                    f"状态：{session.get('status') or 'idle'}"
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
        Div(*bubbles, cls="mt-4 space-y-4")
        if bubbles
        else P("输入需求开始。", cls="mt-4 text-sm text-gray-500"),
        Div(
            *[card(item, session_id, factor_id, index) for index, item in enumerate(cards)],
            cls="mt-4 space-y-3",
        )
        if cards
        else None,
        _continue_repair(session, cards, running),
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
            action=f"/factors/studio/sessions/{session_id}/messages",
            method="post",
            cls="relative",
        ),
        P("Shift+Enter 发送 · Enter 换行", cls="mt-1 text-right text-xs text-gray-400"),
        cls="border-t border-gray-200 bg-white p-3",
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
    openDetails = Array.prototype.filter.call(
      target.querySelectorAll('details'),
      function (item) { return item.open && item.id; }
    ).map(function (item) { return item.id; });
  });
  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail.target;
    if (!target || target.id !== 'studio-thread') return;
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
            hx_get=f"/factors/studio/sessions/{session_id}/panel",
            hx_trigger="every 2s",
            hx_preserve="true",
            hx_swap="innerHTML",
            cls="min-h-0 flex-1 overflow-y-auto px-5 py-5",
        ),
        _composer(session_id, _kind_of(session)),
        _thread_scroll_script(),
        _composer_autofocus_script(),
        cls=(
            "flex min-h-[70vh] flex-1 flex-col overflow-hidden rounded-xl border "
            "border-gray-100 bg-gray-50 shadow-sm lg:h-[calc(100vh-10rem)]"
        ),
        id="studio-main",
    )


#: Session title per artifact kind; also the "new session" default.
_KIND_TITLES = {
    "factor": "新的 AI 因子会话",
    "data_provider": "新的 AI 数据源会话",
    "strategy": "新的 AI 策略会话",
}
_KIND_COMPOSER_HINTS = {
    "factor": "描述因子想法，例如：写一个 20 日缩量反转因子，并按证券分组计算",
    "data_provider": "描述数据源，例如：把本地 CSV 接入为只提供 st_status 的数据源",
    "strategy": "描述策略，例如：写一个 30 分钟放量突破策略，只做已闭合 bar",
}
_ARTIFACT_LABELS = {"factor": "因子", "data_provider": "数据源", "strategy": "策略"}


def _kind_of(session: dict[str, Any] | None) -> str:
    return str((session or {}).get("artifact_kind") or "factor")


def _studio_body(req: Request) -> Any:
    if not _configured():
        return _config_panel()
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
        session = create_session(_KIND_TITLES["factor"])
    return Div(
        _conversation(session),
        _session_sidebar(str(session["session_id"])),
        cls="flex flex-col gap-5 lg:flex-row lg:items-stretch",
    )


@rt("/")
def index(req: Request) -> Any:
    layout = _layout("AI 写因子")
    layout.set_main_block(lambda: Div(_studio_body(req), cls="py-6"))
    return layout.render(req)


@rt("/config", methods=["POST"])
async def save_config(req: Request) -> Any:
    form = await req.form()
    values = {key: form.get(key) for key in AI_FORM_FIELD_KEYS}
    try:
        save_ai_assistant_config(config_from_form(values, existing=load_ai_assistant_config()))
    except Exception as exc:
        panel = _config_panel(str(exc))
        layout = _layout("AI 写因子")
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
async def new_session() -> RedirectResponse:
    session = create_session()
    return RedirectResponse(f"/factors/studio/?session_id={session['session_id']}", status_code=303)


@rt("/sessions/{session_id}/rename", methods=["POST"])
async def rename_session(session_id: str, req: Request) -> RedirectResponse:
    form = await req.form()
    title = str(form.get("title") or "").strip()[:80]
    if title and get_session(session_id) is not None:
        update_session(session_id, title=title)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


@rt("/sessions/{session_id}/messages", methods=["POST"])
async def post_message(req: Request, session_id: str) -> RedirectResponse:
    form = await req.form()
    text = str(form.get("message") or "").strip()
    rounds = str(form.get("auto_repair_rounds") or "").strip()
    override = int(rounds) if rounds.isdigit() and int(rounds) > 0 else None
    session = get_session(session_id)
    if session is not None and not session.get("active_factor_id"):
        recovered = latest_factor_id(session_id)
        if recovered:
            update_session(session_id, active_factor_id=recovered)
    if text and _configured() and session is not None:
        start_agent_round(session_id, text, auto_repair_rounds=override)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


@rt("/sessions/{session_id}/panel")
def session_panel(session_id: str) -> Any:
    session = get_session(session_id)
    if session is None:
        return Div("会话不存在。", cls="text-sm text-red-600")
    return _conversation_content(session)


@rt("/sessions/{session_id}/cancel", methods=["POST"])
async def cancel(session_id: str) -> RedirectResponse:
    cancel_session(session_id)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


@rt("/sessions/{session_id}/actions/track", methods=["POST"])
async def action_track(session_id: str) -> RedirectResponse:
    session = get_session(session_id)
    factor_id = str((session or {}).get("active_factor_id") or "")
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
    factor_id = str((session or {}).get("active_factor_id") or "")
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


__all__ = ["factors_studio_app"]
