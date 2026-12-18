"""Gate URL-bearing workshop messages on the one-time web confirmation."""

from __future__ import annotations

from typing import Any

from quantide.service import source_url_confirm as confirm
from quantide.service.ai_studio_store import (
    append_message,
    get_session,
    list_messages,
    update_session,
)
from quantide.service.source_url_safety import extract_urls


def _remember_user_message(session_id: str, message: str) -> None:
    """Keep the user's original request visible while a URL waits for confirmation."""
    text = str(message or "").strip()
    if not text or get_session(session_id) is None:
        return
    messages = list_messages(session_id)
    if (
        messages
        and messages[-1].get("role") == "user"
        and str(messages[-1].get("content") or "").strip() == text
    ):
        return
    append_message(session_id, "user", text)


def url_confirmation_gate(state: Any, user_text: str) -> dict[str, Any] | None:
    """Return an awaiting_confirmation result until every URL is explicitly approved."""
    if state.profile.kind not in {"data_provider", "quote_provider"} or state.replay:
        return None
    urls = extract_urls(user_text)
    if not urls:
        return None
    pending = confirm.pending_confirmations(state.session_id)
    if not pending:
        approved = set(confirm.approved_urls(state.session_id))
        if all(url in approved for url in urls):
            return None
        pending = confirm.request_confirmation(state.session_id, user_text)
    update_session(state.session_id, status="awaiting_confirmation")
    _remember_user_message(state.session_id, user_text)
    return {
        "status": "awaiting_confirmation",
        "content": "读取网址前需要你先在页面上确认继续或中止。",
        "cards": state.cards,
        "pending_urls": [row["url"] for row in pending],
    }


def queue_confirmation(session_id: str, kind: str, message: str) -> bool:
    """Persist a pending confirmation before starting any agent work; return whether queued.

    A message with a URL only waits when no matching URL was already approved in this session.
    """
    if kind not in {"data_provider", "quote_provider"}:
        return False
    urls = extract_urls(message)
    if not urls:
        return False
    approved = set(confirm.approved_urls(session_id))
    if all(url in approved for url in urls):
        return False
    confirm.request_confirmation(session_id, message)
    update_session(session_id, status="awaiting_confirmation")
    _remember_user_message(session_id, message)
    return True
