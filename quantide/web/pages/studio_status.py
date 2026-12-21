"""Compact, independently refreshed workbench session metadata."""

from typing import Any

from fasthtml.common import Span

from quantide.service.ai_agent import session_phase
from quantide.service.ai_progress import legacy_study

_LABELS = {
    "idle": "待输入",
    "running": "已中断",
    "cancelling": "停止中",
    "cancelled": "已停止",
    "failed": "失败",
    "completed": "已完成",
    "awaiting_confirmation": "待确认网址",
    "awaiting_input": "待配置凭证",
}


def status_text(session: dict[str, Any], cards: list[dict[str, Any]]) -> str:
    phase = session_phase(str(session["session_id"]))
    if phase:
        return phase
    status = str(session.get("status"))
    if status == "failed" and legacy_study(cards):
        return "研究已完成"
    return _LABELS.get(status, "待输入")


def status_label(item: dict[str, Any], text: str, *, refresh: bool = False) -> Any:
    busy = text.endswith("中")
    stamp = str(item.get("updated_at") or "")[5:16].replace("T", " ")
    return Span(
        Span(
            cls="inline-block h-3 w-3 rounded-full border-2 border-gray-500 border-t-transparent "
            "motion-safe:animate-spin",
            aria_hidden="true",
        )
        if busy
        else None,
        Span(text, cls="font-medium text-gray-800 whitespace-nowrap" if busy else ""),
        None if busy else Span(f"· {stamp}", cls="whitespace-nowrap"),
        id=f"studio-status-{item['session_id']}",
        role="status",
        title=stamp,
        data_busy="true" if busy else "false",
        hx_swap_oob="outerHTML" if refresh else None,
        cls="inline-flex flex-wrap items-center gap-1",
    )


def current_cards(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stop at the latest user boundary even before the first tool result arrives."""
    for row in reversed(messages):
        if row.get("role") == "user":
            break
        if row.get("role") == "assistant" and row.get("step_cards"):
            return list(row["step_cards"])
    return []


def understood_requests(messages: list[dict[str, Any]]) -> set[int]:
    """Pin a cumulative round's single acknowledgement to its initiating user message."""
    requests: set[int] = set()
    owner = None
    for index, row in enumerate(messages):
        if row["role"] == "user":
            owner = index
        elif owner is not None and row["role"] == "assistant":
            if any(c.get("stage") == "understand" for c in row.get("step_cards") or []):
                requests.add(owner)
                owner = None
    return requests


def thread_view(session: dict[str, Any]) -> dict[str, Any]:
    """Read the active phase once per response for both the thread and its sidebar."""
    from quantide.service.ai_studio_store import list_messages

    messages = list_messages(session["session_id"])
    cards = current_cards(messages)
    return dict(session, messages=messages, cards=cards, phase=status_text(session, cards))


def step_history(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize old snapshots without rewriting the underlying audit trail."""
    result = []
    for item in cards:
        if item.get("stage") == "repair":
            title = str(item.get("title", "")).replace("自动修复第", "第")
            item = dict(item, title=f"自动修复{title}校验", status="failed", status_text="未通过")
        elif item.get("status") == "running":
            item = dict(item, status="done", status_text="已记录")
        result.append(item)
    return result


def phase_cell(status: str, cards: list[dict[str, Any]]) -> Any:
    from fasthtml.common import Div

    if not status.endswith("中"):
        return None
    previous = sum(item.get("stage") == "repair" for item in cards)
    subtitle = f"第 {previous + 1} 轮 · " if previous else ""
    return Div(
        Div("AI", cls="text-xs text-gray-500 mb-1"),
        Div(
            Span(
                cls="inline-block h-3 w-3 rounded-full border-2 border-gray-500 "
                "border-t-transparent motion-safe:animate-spin",
                aria_hidden="true",
            ),
            Span(subtitle + status + "…"),
            cls="inline-flex items-center gap-2 rounded-xl "
            "bg-white px-4 py-3 text-sm text-gray-700 shadow-sm",
        ),
        id="studio-current-step",
        role="status",
        aria_live="polite",
        cls="mt-4",
    )
