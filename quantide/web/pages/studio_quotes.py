"""Display machine-checked quote plans and explicit observation and selection controls."""

from __future__ import annotations

import asyncio
from typing import Any

from fasthtml.common import Button, Details, Div, Form, Input, Label, P, Summary, Textarea
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.config.realtime_source import workshop_choice
from quantide.core.atomic_files import read_json_dict
from quantide.providers.qt_text import DEFAULT_ENDPOINT
from quantide.providers.quote_plan import NAMES, parse_plan
from quantide.providers.quote_plan import digest as fingerprint
from quantide.providers.quote_wire import ORIGINS, origin
from quantide.service.ai_quote_tools import draft_path
from quantide.service.ai_studio_store import append_message, get_session
from quantide.service.ai_tool_support import AIToolError
from quantide.service.quote_day import DEFAULT_SYMBOLS, SAMPLE_RULE, difference_lines
from quantide.service.quote_observation import ACTIVE, observation, report, saved_plans

_STATUS = {
    "SCHEDULED": "待开盘",
    "OBSERVING": "采样中",
    "WAITING": "等待历史日线",
    "PASS": "样本通过",
    "REVIEW": "待人工判断",
    "FAIL": "未通过",
    "INCONCLUSIVE": "证据不足",
}


def _settings(symbols: str, source: str, endpoint: str) -> Any:
    default = set(symbols.split(", ")) == set(DEFAULT_SYMBOLS)
    custom = source == "qt_text" and endpoint not in {"", DEFAULT_ENDPOINT}
    return Details(
        Summary(
            "观察样本 · 沪深各 6 只" if default else "观察样本 · 自选证券",
            cls="cursor-pointer text-gray-600",
        ),
        Label(
            "观察证券",
            Textarea(
                symbols,
                name="symbols",
                required=True,
                rows=3,
                title="用逗号或换行分隔，代码需带市场后缀。",
                cls="q-input w-full text-sm",
                style="height:auto",
            ),
            P(SAMPLE_RULE, cls="text-xs text-gray-600"),
            cls="mt-2 block",
        ),
        Details(
            Summary("使用其他兼容服务", cls="cursor-pointer text-gray-600"),
            Input(
                name="endpoint",
                type="url",
                value=endpoint if custom else "",
                placeholder="留空使用腾讯财经",
                title="仅限其他兼容服务，以 /q= 结尾的 HTTPS 地址",
                cls="q-input w-full text-sm",
            ),
            open=custom,
            id="quote-other-service",
            cls="mt-2",
        )
        if source == "qt_text"
        else None,
        open=custom,
        id="quote-settings",
        cls="w-full text-sm",
    )


def _form(
    session_id: str,
    digest: str,
    action: str,
    title: str,
    symbols: str = "",
    *,
    source: str = "",
    run_id: str = "",
    endpoint: str = "",
    consent_text: str = "我确认有权使用此行情源",
) -> Any:
    return Form(
        Input(type="hidden", name="fingerprint", value=digest),
        Input(type="hidden", name="action", value=action),
        _settings(symbols, source, endpoint) if action == "start" else None,
        Label(
            "行情地址 ",
            Input(
                name="endpoint",
                type="url",
                required=True,
                placeholder="供应商提供的 HTTPS 地址",
                title="不含账号、密钥或查询参数",
                cls="q-input text-sm",
            ),
        )
        if source == "json"
        else None,
        Label(
            Input(type="checkbox", name="authorized", value="yes", required=True),
            f" {consent_text}",
            cls="text-xs text-gray-600",
        )
        if source in {"qt_text", "wire"}
        else None,
        Input(type="hidden", name="run_id", value=run_id),
        Button(title, type="submit", cls="q-btn q-btn--sm q-btn--ghost", style="width:auto"),
        action=f"/factors/studio/sessions/{session_id}/observation",
        method="post",
        cls="mt-2 flex flex-wrap items-center gap-3",
    )


def _controls(
    session_id: str, digest: str, state: dict[str, Any], running: bool, source: str
) -> Any:
    status = state.get("status")
    if running:
        return _form(session_id, digest, "stop", "暂停观察")
    if status in {"SCHEDULED", "OBSERVING"}:
        return _form(session_id, digest, "resume", "恢复本次观察", run_id=state["run_id"])
    if status == "WAITING":
        return None
    if status == "PASS":
        if state.get("identity") == workshop_choice().get("identity"):
            return P("已选用。重启后台服务后生效，不会中断正在运行的仿真。")
        return _form(session_id, digest, "activate", "下次启动使用此行情源", run_id=state["run_id"])
    if status == "REVIEW":
        return _form(
            session_id,
            digest,
            "accept_review",
            "确认接入并保留风险提示",
            run_id=state["run_id"],
            consent_text="我已阅读差异并接受风险提示",
        )
    if status == "FAIL":
        note = (
            "已将失败证据交给原 AI 会话。"
            if state.get("auto_feedback_sent")
            else "请查看失败原因。"
        )
        return P("观察未通过。" + note, cls="text-xs text-gray-600")
    symbols = ", ".join(state.get("symbols", DEFAULT_SYMBOLS))
    return _form(
        session_id,
        digest,
        "start",
        "安排一日观察",
        symbols,
        source=source,
        endpoint=state.get("endpoint", ""),
    )


def _sample_details(state: dict[str, Any]) -> Any:
    symbols = state.get("symbols", [])
    if not symbols:
        return None
    return Details(
        Summary(f"采样明细 · {len(symbols)} 只证券", cls="cursor-pointer"),
        *[
            P(
                f"{symbol} · {asset.get('count', 0)} 帧 · {len(asset.get('slots', []))}/8 时段 · "
                f"首次接收 {asset.get('first_received', '')[11:19] or '—'} · "
                f"最后报价 {asset.get('last', {}).get('ts', '')[11:19] or '—'}",
                " · " + reason if (reason := state.get("unverified", {}).get(symbol)) else None,
                cls="text-xs text-gray-600",
            )
            for symbol in symbols
            for asset in [state["assets"].get(symbol, {})]
        ],
        id="quote-sample-details",
    )


def _match_summary(state: dict[str, Any]) -> Any:
    stats = state.get("match_stats") or {}
    if not stats:
        return None
    ratio = float(stats.get("sample_ratio") or 0) * 100
    rates = stats.get("field_rates") or {}
    fields = "，".join(f"{key} {float(value) * 100:.0f}%" for key, value in rates.items())
    return Details(
        Summary("日线对照统计", cls="cursor-pointer"),
        P(
            f"{stats.get('passing_assets', 0)}/{stats.get('eligible_assets', 0)} 只证券"
            "达到多数匹配，"
            f"样本比例 {ratio:.0f}%。单只证券至少匹配 {stats.get('minimum_fields', 0)} 个字段。",
            cls="text-xs text-gray-600",
        ),
        P(f"字段匹配率 · {fields}", cls="text-xs text-gray-600") if fields else None,
        id="quote-match-summary",
    )


def _mismatch(session: dict[str, Any], digest: str, state: dict[str, Any]) -> Any:
    if state.get("status") not in {"FAIL", "REVIEW", "PASS"}:
        return None
    if state.get("protocol_failed") and not session["phase"].endswith("中"):
        return _form(
            session["session_id"], digest, "analyze", "重试 AI 修复", run_id=state["run_id"]
        )
    if not state.get("differences"):
        return None
    return Div(
        Details(
            Summary("查看差异 · 实时合成值 / 历史值", cls="cursor-pointer"),
            *[
                P(line, cls="text-xs text-gray-600")
                for line in difference_lines(state, localized=True)
            ],
            id="quote-difference-details",
        ),
        None
        if state.get("status") != "FAIL" or session["phase"].endswith("中")
        else _form(
            session["session_id"], digest, "analyze", "重试 AI 修复", run_id=state["run_id"]
        ),
    )


def _previous_result(previous: dict[str, Any]) -> Any:
    if not previous:
        return None
    stamp = previous.get("updated", "")[:19].replace("T", " ")
    day = previous["day"]
    when = f"{stamp}（目标交易日 {day}）" if stamp and stamp[:10] != day else stamp or day
    batch = f"收到 {previous['frames']} 批报文，" if previous["frames"] else ""
    message = previous["message"]
    if message.startswith("open 必须是有限正数"):
        message = "未取得有效开盘价，采样提前停止。"
    return P(
        f"上次观察：{when} · {_STATUS[previous['status']]} · "
        f"{batch}有效样本 {previous['confirmed']}/{previous['total']}。{message}",
        cls="text-sm text-gray-600",
    )


def _progress(state: dict[str, Any], running: bool) -> Any:
    if not state:
        return P("样例格式已通过，尚未实测。09:25 后安排的观察从下一交易日开始。")
    status = state["status"]
    label = _STATUS[status]
    if not running and status in {"SCHEDULED", "OBSERVING"}:
        label = "已暂停" if state.get("paused") else "已安排，等待服务恢复"
    note = state["message"]
    if status == "WAITING":
        note += "。日线同步完成后自动对照。"
    return Div(
        P(f"{state['day']} · {label} · {note}"),
        _previous_result(state.get("previous") or {}),
        _match_summary(state),
        P(f"本地已留存 {state['frames']} 批报文，可用于修复回放。", cls="text-xs text-gray-600")
        if state.get("frames")
        else None,
        _sample_details(state),
    )


def saved_quote_menu() -> Any:
    plans = saved_plans()
    if not plans:
        return None
    return Details(
        Summary("保留的行情方案", cls="cursor-pointer text-sm text-gray-600"),
        Form(
            *[
                Button(
                    title,
                    type="submit",
                    name="provider_id",
                    value=key,
                    title="用此方案创建新会话",
                    cls="q-btn q-btn--sm q-btn--ghost",
                )
                for key, title in plans.items()
            ],
            method="post",
            action="/factors/studio/quotes/reopen",
            cls="mt-1 flex flex-col items-start",
        ),
        cls="mt-2",
    )


def _research_info(plan: dict[str, Any]) -> Any:
    if plan["source"] != "wire":
        return None
    service = ORIGINS[origin(plan["endpoint"])]
    return Div(
        P(f"行情将从{service}获取。观察只发送样本证券代码。"),
        P(
            "本机最多保留最近两次观察报文。发送给 AI 分析时，只提供差异和列结构，不发送原始报文。"
            "修复会自动回放，仍需重新观察后才能启用。",
            cls="text-xs text-gray-600",
        ),
    )


def quote_panel(session: dict[str, Any]) -> tuple[str, Any]:
    if session.get("artifact_kind") != "quote_provider":
        return "", None
    key = session["session_id"]
    path = draft_path(session.get("active_factor_id") or "quote_" + key)
    if not path.is_file():
        return "", None
    source = path.read_text(encoding="utf-8")
    digest = fingerprint(source)
    if read_json_dict(path.with_suffix(".schema.json")).get("fingerprint") != digest:
        return digest, P("当前方案尚未通过离线格式校验。", cls="text-sm mt-3")
    plan = parse_plan(source)
    state = report(path, source)
    running = observation.running(path, digest)
    selected = workshop_choice().get("identity", "")
    version = f"{digest}:{state.get('updated')}:{state.get('status')}:{running}:{selected}:checked"
    return version, Div(
        P(f"{NAMES[plan['source']]} · 一日观察", cls="font-medium"),
        P("已自动配置。与内置演示使用同一家数据服务，需单独确认使用权限。")
        if plan["source"] == "qt_text" and not state
        else None,
        _research_info(plan),
        _progress(state, running),
        _mismatch(session, digest, state),
        P(
            (
                "系统每分钟采样。09:25 前收到的集合竞价数据会保留，但不会直接作为开盘证据。"
                "收盘后使用 09:25 至 09:30 的有效报价和本地未复权日线进行对照。观察不参与仿真。"
            )
            if not state or state.get("status") in ACTIVE
            else "本次观察已生成判定报告，请查看字段差异和系统建议。",
            cls="text-xs text-gray-600",
        ),
        _controls(key, digest, state, running, plan["source"])
        if running or not session["phase"].endswith("中")
        else None,
        cls="mt-4 space-y-2 rounded-lg border bg-white p-4 text-sm",
    )


async def observe(session_id: str, req: Request) -> RedirectResponse:
    session = get_session(session_id)
    if not session or session.get("artifact_kind") != "quote_provider":
        return RedirectResponse("/factors/studio/", status_code=303)
    form = await req.form()
    action = str(form.get("action"))
    digest = str(form.get("fingerprint"))
    run_id = str(form.get("run_id") or "")
    try:
        await asyncio.to_thread(
            observation.session_request,
            session_id,
            digest,
            action,
            str(form.get("symbols") or ""),
            str(form.get("endpoint") or "").strip(),
            run_id,
            authorized=form.get("authorized") == "yes",
        )
    except (AIToolError, OSError, ValueError) as exc:
        if get_session(session_id):
            append_message(session_id, "assistant", f"观察操作未完成：{exc}")
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)
