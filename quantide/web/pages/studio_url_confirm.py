"""One-time user confirmation and optional diagnostics for URL-based AI workshops."""

from __future__ import annotations

from typing import Any

from fasthtml.common import Button, Div, Form, P, Pre, Span

from quantide.service import source_url_confirm as confirm
from quantide.service.source_url_safety import SAFETY_WARNINGS


def url_confirmation_panel(session: dict[str, Any]) -> Any:
    """Render the explicit continue/abort gate; no URL is read before approval."""
    session_id = str(session.get("session_id") or "")
    pending = confirm.pending_confirmations(session_id) if session_id else []
    if not pending:
        return None
    base = f"/factors/studio/sessions/{session_id}/url-confirm"
    urls = Div(
        *[
            P(f"网址：{row['url']}", cls="break-all text-sm font-medium text-gray-900")
            for row in pending
        ],
        cls="mt-2 space-y-1",
    )
    warnings = Div(
        *[P(f"· {line}", cls="text-xs text-amber-900 mt-1") for line in SAFETY_WARNINGS],
        cls="mt-2",
    )
    diagnostics = [
        Div(
            P(
                "网址安全检查诊断（可复制发给其他 AI 或懂技术的人独立判断）：",
                cls="text-xs font-medium mt-2",
            ),
            Pre(
                row["diagnostic"],
                cls=(
                    "mt-1 max-h-60 overflow-auto whitespace-pre-wrap rounded "
                    "bg-gray-50 p-2 text-xs text-gray-700"
                ),
            ),
        )
        for row in pending
        if row.get("diagnostic")
    ]
    return Div(
        P("读取网址前请确认", cls="text-sm font-semibold text-gray-900"),
        urls,
        warnings,
        Div(
            Form(
                Button("继续，读取此网址", type="submit", cls="q-btn q-btn--sm"),
                action=base + "/approve",
                method="post",
                cls="inline",
            ),
            Form(
                Button("中止，不读取", type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
                action=base + "/reject",
                method="post",
                cls="inline ml-2",
            ),
            Form(
                Button("生成安全检查诊断", type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
                action=base + "/diagnose",
                method="post",
                cls="inline ml-2",
            ),
            cls="mt-3 flex flex-wrap items-center gap-1",
        ),
        *diagnostics,
        Span(
            "确认前不会读取网页内容；诊断也不会读取网页正文。",
            cls="block mt-2 text-xs text-gray-500",
        ),
        id="studio-url-confirm",
        cls="mt-4 rounded-xl border border-amber-300 bg-amber-50 p-4 text-sm",
    )


def confirm_pending_urls(
    session_id: str,
    action: str,
    *,
    configured: bool,
    running: Any,
    start_agent: Any,
) -> str:
    """Apply one URL-confirmation action after the page has checked admin scope."""
    from quantide.service import source_url_confirm as confirm
    from quantide.service.ai_studio_store import append_message, get_session, update_session

    session = get_session(session_id)
    if not session:
        return ""
    if action == "diagnose":
        return confirm.diagnose_pending(session_id)
    if action == "reject":
        confirm.reject_pending(session_id)
        update_session(session_id, status="cancelled")
        append_message(
            session_id,
            "assistant",
            "已中止：没有读取该网址，也未生成或修改数据源。",
        )
        return "rejected"
    message, _ = confirm.approve_pending(session_id)
    if message and configured and not running(session_id):
        start_agent(session_id, message, resume=True)
    return "approved"


__all__ = ["confirm_pending_urls", "url_confirmation_panel"]
