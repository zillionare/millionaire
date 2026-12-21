"""Shared session and provider status helpers for AI Studio provider panels."""

from __future__ import annotations

from typing import Any

from fasthtml.common import A, Div, Form, Input, P
from fasthtml.common import Button as ActionButton
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.responses import Response as StarletteResponse

from quantide.service.ai_studio_store import append_message, get_session


def provider_kind(session: dict[str, Any] | None) -> str:
    return str((session or {}).get("artifact_kind") or "factor")


def is_data_provider(session: dict[str, Any] | None) -> bool:
    return provider_kind(session) == "data_provider"


def provider_status(provider_id: str) -> str:
    from quantide.service import provider_service

    try:
        listing = provider_service.list_providers_isolated()
    except Exception:
        return ""
    for item in listing.get("providers") or []:
        if isinstance(item, dict) and item.get("provider_id") == provider_id:
            return str(item.get("status") or "")
    return ""


def session_provider_id(session: dict[str, Any]) -> str:
    from quantide.web.pages.studio_status import thread_view

    provider_id = str(session.get("active_factor_id") or "").strip()
    if provider_id:
        return provider_id
    panel = thread_view(session)
    for card in reversed(panel["cards"]):
        if isinstance(card, dict) and card.get("stage") == "wind_tunnel":
            return str(card.get("provider_id") or "").strip()
    return ""


def provider_session_id(
    session_id: str,
    req: Request,
    *,
    failure: str,
    missing_message: str = "",
) -> tuple[str | None, Any]:
    """Validate admin scope/session kind and resolve the session's provider id."""
    if not req.scope.get("user_is_admin"):
        return None, StarletteResponse("Forbidden", status_code=403)
    session = get_session(session_id)
    if session is None or not is_data_provider(session):
        return None, RedirectResponse("/factors/studio/", status_code=303)
    provider_id = session_provider_id(session)
    if not provider_id:
        message = missing_message or (f"{failure}：当前会话尚未记录任何数据源标识（provider_id）。")
        append_message(session_id, "assistant", message)
        return None, RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)
    return provider_id, None


def provider_missing_env_panel(
    session: dict[str, Any], cards: list[dict[str, Any]], running: bool
) -> Any:
    """Offer a one-click deep link + continue button while awaiting credentials."""
    if running or str(session.get("status") or "") != "awaiting_input":
        return None
    settings_url = ""
    names: list[str] = []
    for card in reversed(cards):
        if not isinstance(card, dict) or str(card.get("code") or "") != "missing_env":
            continue
        settings_url = str(card.get("settings_url") or "").strip()
        names = [str(name) for name in card.get("missing_env") or [] if str(name).strip()]
        break
    from quantide.service.ai_provider_context import provider_secrets_url

    settings_url = settings_url or provider_secrets_url(names)
    listed = "、".join(names) if names else "所需凭证"
    session_id = str(session.get("session_id") or "")
    form = (
        Form(
            Input(type="hidden", name="message", value="已保存"),
            ActionButton("已保存，继续校验", type="submit", cls="q-btn q-btn--sm"),
            action=f"/factors/studio/sessions/{session_id}/messages",
            method="post",
            cls="mt-2 inline-flex",
        )
        if session_id
        else None
    )
    return Div(
        P(
            f"等待配置数据源凭证：{listed}。请在设置页保存后回到本会话继续校验。",
            cls="text-sm text-amber-900",
        ),
        Div(
            A(
                "前往配置凭证 →",
                href=settings_url,
                cls="q-btn q-btn--sm q-btn--ghost",
                data_missing_env_link="1",
            ),
            form,
            cls="mt-3 flex flex-wrap items-center gap-2",
        ),
        cls="mt-4 rounded-xl border border-amber-300 bg-amber-50 p-4",
        data_missing_env_panel="1",
    )


__all__ = [
    "is_data_provider",
    "provider_kind",
    "provider_missing_env_panel",
    "provider_session_id",
    "provider_status",
    "session_provider_id",
]
