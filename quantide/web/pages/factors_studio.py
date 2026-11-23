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
    Pre,
    Script,
    Span,
    Summary,
    Table,
    Tbody,
    Td,
    Textarea,
    Th,
    Thead,
    Tr,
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
from quantide.web.theme import AppTheme

factors_studio_app, rt = fast_app(hdrs=AppTheme.headers())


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


def _number(value: Any, digits: int = 3) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _percent(value: Any, digits: int = 2) -> str:
    try:
        return f"{float(value) * 100:+.{digits}f}%"
    except (TypeError, ValueError):
        return "—"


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


def _status_badge(item: dict[str, Any]) -> Span:
    status = str(item.get("status_text") or item.get("status") or "")
    tone = {
        "PASS": "bg-green-50 text-green-700",
        "passed": "bg-green-50 text-green-700",
        "FAIL": "bg-red-50 text-red-700",
        "failed": "bg-red-50 text-red-700",
        "done": "bg-blue-50 text-blue-700",
        "running": "bg-amber-50 text-amber-700",
    }.get(status, "bg-gray-100 text-gray-600")
    return Span(status or "—", cls=f"rounded-full px-2 py-0.5 text-xs {tone}")


def _difference(item: dict[str, Any]) -> Any:
    difference = item.get("first_difference")
    if not isinstance(difference, dict):
        return None
    return P(
        f"首次差异：{difference.get('date') or difference.get('time') or '—'} · "
        f"{difference.get('asset') or '—'} · 期望 {difference.get('expected')} / "
        f"实际 {difference.get('actual')}",
        cls="mt-1 text-xs text-red-700",
    )


def _code_block(item: dict[str, Any], index: int = 0) -> Any:
    code = str(item.get("code") or "")
    if not code:
        return None
    factor_id = str(item.get("factor_id") or "unknown")
    return Details(
        Summary("查看生成代码（默认折叠）", cls="cursor-pointer text-xs font-medium text-gray-600"),
        Pre(
            code,
            cls="mt-2 max-h-80 overflow-auto rounded-lg bg-gray-950 p-3 text-xs text-gray-100",
        ),
        id=f"code-{factor_id}-{index}",
        cls="mt-2",
    )


def _ic_missing(item: dict[str, Any]) -> Any:
    """Say plainly that no IC numbers exist yet instead of only a red badge."""
    if item.get("results"):
        return None
    reason = str(item.get("message") or "").strip()
    text = "IC 与十分位研究尚未完成，暂无可展示的 IC 数值。"
    if reason:
        text = f"{text}原因：{reason}"
    return P(text, cls="mt-1 text-xs text-amber-800")


def _ic_table(item: dict[str, Any]) -> Any:
    rows = item.get("results") or []
    if not rows:
        return None
    body = []
    for row in rows:
        rank = row.get("rank_ic") or {}
        deciles = row.get("deciles") or {}
        body.append(
            Tr(
                Td(str(row.get("holding_days") or "—")),
                Td(_number(rank.get("mean"), 4)),
                Td(_number(rank.get("icir"), 3)),
                Td(_percent(deciles.get("d1_minus_d10"))),
                Td(str(row.get("as_of_date") or "—")),
            )
        )
    return Table(
        Thead(Tr(Th("持有期"), Th("RankIC"), Th("ICIR"), Th("D1-D10"), Th("截至"))),
        Tbody(*body),
        cls="mt-2 w-full text-left text-xs",
    )


def _orthogonality(item: dict[str, Any]) -> Any:
    ortho = item.get("orthogonality") or {}
    if not ortho:
        return None
    peer = ortho.get("nearest_peer_id") or "—"
    corr = _number(ortho.get("max_abs_rank_corr"), 3)
    warning = " · 高共线性" if ortho.get("high_collinearity") else ""
    return P(f"最高相关现有因子：{peer} · |ρ| {corr}{warning}", cls="mt-1 text-xs text-gray-600")


def _baseline_preset_id(factor_id: str) -> str:
    from quantide.service.factor_presets import list_presets

    try:
        for preset in list_presets():
            if factor_id not in preset.features:
                return preset.preset_id
    except Exception:
        return ""
    return ""


def _card_actions(item: dict[str, Any], session_id: str, factor_id: str) -> Any:
    if not factor_id or item.get("stage") != "wind_tunnel" or item.get("status") != "passed":
        return None
    baseline_id = _baseline_preset_id(factor_id)
    return Div(
        Form(
            ActionButton("开启每日自动跟踪", type="submit", cls="q-btn"),
            action=f"/factors/studio/sessions/{session_id}/actions/track",
            method="post",
            cls="inline",
        ),
        Form(
            Input(type="hidden", name="baseline_preset_id", value=baseline_id),
            ActionButton("加入因子组合做消融回测", type="submit", cls="q-btn ml-2"),
            action=f"/factors/studio/sessions/{session_id}/actions/preset",
            method="post",
            cls="inline",
        ),
        A(
            "查看因子详情页 →",
            href=f"/factors/{factor_id}",
            cls="ml-3 text-sm text-gray-600 underline hover:text-gray-900",
        ),
        cls="mt-3 flex flex-wrap items-center gap-2",
    )


def _ablation_result(item: dict[str, Any]) -> Any:
    ablation = item.get("ablation") or {}
    baseline = ablation.get("baseline") or {}
    variants = ablation.get("variants") or []
    if not baseline or not variants:
        return None
    variant = variants[0]
    baseline_metrics = baseline.get("metrics") or {}
    equity = variant.get("equity_curve") or []
    final_equity = equity[-1].get("total") if equity else None
    shap_names = [
        str(feature.get("feature") or feature.get("name") or "")
        for feature in variant.get("shap_top_features") or []
        if feature.get("feature") or feature.get("name")
    ]
    return Div(
        P("消融回测结果", cls="mt-3 text-xs font-medium text-gray-800"),
        P(
            f"基准年化：{_percent(baseline_metrics.get('annual_return'))} · "
            f"变体年化：{_percent(variant.get('annual_return'))} · "
            f"超额：{_percent(variant.get('annual_excess'))}",
            cls="mt-1 text-xs text-gray-600",
        ),
        P(
            f"变体最大回撤：{_percent(variant.get('max_drawdown'))} · "
            f"换手：{_number(variant.get('turnover'))} · "
            f"交易：{_number(variant.get('trade_count'), 0)} 笔 · "
            f"总费用：{_number(variant.get('total_fees'), 2)}",
            cls="mt-1 text-xs text-gray-600",
        ),
        P(
            f"净值曲线：{len(equity)} 个交易日 · 期末净值：{_number(final_equity, 2)}",
            cls="mt-1 text-xs text-gray-600",
        ),
        P(
            "SHAP：" + ("、".join(shap_names) if shap_names else "无可用归因"),
            cls="mt-1 text-xs text-gray-600",
        ),
        cls="mt-2 rounded-lg bg-gray-50 p-3",
    )


def _preset_section(item: dict[str, Any]) -> Div:
    preset = item.get("preset") or {}
    children: list[Any] = []
    if preset:
        children.append(
            P(
                f"因子组合：{preset.get('preset_id')} · {len(preset.get('features') or [])} 个因子",
                cls="mt-1 text-xs text-gray-600",
            )
        )
    children.append(_ablation_result(item))
    message = str(item.get("message") or "").strip()
    if message and not item.get("ablation"):
        children.append(P(message, cls="mt-1 text-xs text-red-600"))
    return Div(*children)


_UNIVERSE_WARNINGS = {
    "st_history_unavailable": "缺少历史 ST 状态，ST 排除结果可能不完整。",
    "st_history_incomplete": "部分日期或股票缺少 ST 状态，ST 排除结果可能不完整。",
    "st_status_conflict": "ST 状态来源存在冲突，请核对数据。",
    "calendar_unavailable": "缺少权威交易日历，上市天数过滤存在数据缺口。",
    "market_cap_unavailable_amount_20d_cap": "缺少市值数据，已改按 20 日成交额限制证券池。",
    "amount_unavailable_no_cap": "缺少成交额数据，证券池数量上限未能执行。",
}


def _universe_config(config: dict[str, Any]) -> Any:
    labels = (
        ("exclude_st", "排除 ST"),
        ("exclude_suspended", "排除停牌"),
        ("exclude_limit_locked_on_close", "排除收盘涨跌停锁定"),
    )
    parts = [
        f"{label}：{'启用' if config[key] else '关闭'}" for key, label in labels if key in config
    ]
    if "min_listing_days" in config:
        parts.append(f"上市至少 {config['min_listing_days']} 个交易日")
    if "max_universe_size" in config:
        limit = config["max_universe_size"]
        parts.append(f"证券池上限：{limit} 只" if limit is not None else "证券池数量不限")
    return P(" · ".join(parts), cls="mt-1 text-xs text-gray-600")


def _study_universe(item: dict[str, Any], index: int = 0) -> Any:
    universe = item.get("universe") or {}
    if not universe:
        return None
    basis_names = {"market_cap": "市值", "amount_20d": "20 日成交额", "none": "未截取"}
    bases = "、".join(basis_names.get(value, value) for value in universe.get("size_bases") or [])
    return Div(
        P("证券池与数据质量", cls="text-xs font-medium text-gray-800"),
        *(
            P(_UNIVERSE_WARNINGS.get(warning, str(warning)), cls="mt-1 text-xs text-amber-800")
            for warning in universe.get("warnings") or []
        ),
        P("本次研究未应用证券池过滤。", cls="mt-1 text-xs text-amber-800")
        if universe.get("applied") is False
        else None,
        Details(
            Summary("生效过滤条件", cls="mt-2 cursor-pointer text-xs text-gray-700"),
            _universe_config(item.get("universe_filter") or universe.get("config") or {}),
            P(
                f"{universe.get('dates', 0)} 个信号日 · "
                f"{universe.get('effective_rows', 0)} 个合格股票日期样本 · "
                f"截取依据：{bases or '未知'}",
                cls="mt-1 text-xs text-gray-600",
            ),
            id=f"universe-details-{index}",
        ),
        cls="mt-3 rounded-lg bg-gray-50 p-3",
    )


def _smoke_check_note(item: dict[str, Any]) -> Any:
    """Surface a failed write-time smoke check next to the generated code."""
    smoke = item.get("smoke_check")
    if not isinstance(smoke, dict) or smoke.get("passed") is not False:
        return None
    stage = str(smoke.get("stage") or "")
    message = str(smoke.get("message") or "")
    return P(
        f"烟雾预检未通过（{stage}）：{message}",
        cls="mt-1 text-xs text-gray-600",
    )


def _card(item: dict[str, Any], session_id: str, factor_id: str, index: int = 0) -> Any:
    stage = str(item.get("stage") or "")
    title = str(item.get("title") or stage)
    children: list[Any] = [
        Div(
            Span(title, cls="font-medium text-gray-900"),
            Span(_status_badge(item), cls="ml-2"),
            cls="flex items-center",
        )
    ]
    if stage == "understand":
        children.append(P(str(item.get("request") or ""), cls="mt-1 text-sm text-gray-600"))
    if stage == "generate":
        children.append(_smoke_check_note(item))
        children.append(_code_block(item, index))
    if stage in {"wind_tunnel", "repair"}:
        children.append(_difference(item))
        children.append(_orthogonality(item))
        for diagnostic in item.get("diagnostics") or []:
            children.append(
                P(
                    f"{diagnostic.get('code')}: {diagnostic.get('message')}",
                    cls="mt-1 text-xs text-gray-600",
                )
            )
    if stage == "study":
        children.append(_study_universe(item, index))
        children.append(_ic_missing(item))
        children.append(_ic_table(item))
        children.append(_orthogonality(item))
    if stage == "preset":
        children.append(_preset_section(item))
    children.append(_card_actions(item, session_id, factor_id))
    return Div(*children, cls="rounded-xl border border-gray-100 bg-white p-4 shadow-sm")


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
            Div(content, cls="rounded-xl bg-white px-4 py-3 text-sm text-gray-800 shadow-sm"),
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
                    str(session.get("title") or "AI 因子会话"),
                    cls="break-words text-xl font-bold",
                ),
                Span(
                    f"状态：{session.get('status') or 'idle'}"
                    + (f" · 当前因子 {factor_id}" if factor_id else ""),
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
            *[_card(item, session_id, factor_id, index) for index, item in enumerate(cards)],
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


def _composer(session_id: str) -> Div:
    return Div(
        Form(
            Textarea(
                name="message",
                rows="1",
                placeholder="描述因子想法，例如：写一个 20 日缩量反转因子，并按证券分组计算",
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
        _composer(session_id),
        _thread_scroll_script(),
        _composer_autofocus_script(),
        cls=(
            "flex min-h-[70vh] flex-1 flex-col overflow-hidden rounded-xl border "
            "border-gray-100 bg-gray-50 shadow-sm lg:h-[calc(100vh-10rem)]"
        ),
        id="studio-main",
    )


def _studio_body(req: Request) -> Any:
    if not _configured():
        return _config_panel()
    session_id = str(req.query_params.get("session_id") or "").strip()
    session = get_session(session_id) if session_id else None
    if session is None:
        sessions = list_sessions()
        session = get_session(str(sessions[0]["session_id"])) if sessions else None
    if session is None:
        session = create_session("新的 AI 因子会话")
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
