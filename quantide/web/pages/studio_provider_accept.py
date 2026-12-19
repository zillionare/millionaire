"""Explicit human acceptance of minor-only provider differences in the studio."""

from __future__ import annotations

import asyncio
from typing import Any

from fasthtml.common import Button as ActionButton
from fasthtml.common import Div, Form, P
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.responses import Response as StarletteResponse

from quantide.service.ai_studio_store import append_message, get_session
from quantide.web.pages.studio_status import thread_view


def _kind_of(session: dict[str, Any] | None) -> str:
    return str((session or {}).get("artifact_kind") or "factor")


def _minor_wind_card(cards: list[dict[str, Any]]) -> dict[str, Any] | None:
    for card in reversed(cards):
        if (
            isinstance(card, dict)
            and card.get("stage") == "wind_tunnel"
            and card.get("minor_only") is True
        ):
            return card
    return None


def _current_provider_status(provider_id: str) -> str:
    try:
        from quantide.service.provider_service import list_providers_isolated

        listing = list_providers_isolated()
    except Exception:
        return ""
    for item in listing.get("providers") or []:
        if isinstance(item, dict) and item.get("provider_id") == provider_id:
            return str(item.get("status") or "")
    return ""


def _max_rel_diff(summary: dict[str, Any]) -> float:
    raw = summary.get("fields")
    fields = raw if isinstance(raw, dict) else {}
    return max(
        (
            float(bucket["max_rel_diff"])
            for bucket in fields.values()
            if isinstance(bucket, dict) and bucket.get("max_rel_diff") is not None
        ),
        default=0.0,
    )


def provider_accept_panel(
    session: dict[str, Any], cards: list[dict[str, Any]], running: bool
) -> Any:
    """Offer the explicit human accept button for minor-only provider diffs."""
    if running or _kind_of(session) != "data_provider":
        return None
    wind = _minor_wind_card(cards)
    if wind is None:
        return None
    provider_id = str(wind.get("provider_id") or session.get("active_factor_id") or "")
    if not provider_id:
        return None
    if _current_provider_status(provider_id) in {"PASS", "ACCEPTED"}:
        return None
    raw_summary = wind.get("difference_summary")
    summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
    diff_count = int(summary.get("diff_count") or 0)
    max_rel = _max_rel_diff(summary)
    session_id = str(session["session_id"])
    return Div(
        P(
            f"{provider_id} 风洞仅有轻微跨源取整差异：{diff_count} 行，"
            f"最大相对误差 {max_rel * 100:.4f}%。确认后可注册并启用，"
            "Provider 源码、声明或样本集变化会立即失效。",
            cls="text-sm text-amber-800",
        ),
        Form(
            ActionButton(
                "接受轻微差异并注册",
                type="submit",
                cls="q-btn q-btn--sm q-btn--ghost",
            ),
            action=f"/factors/studio/sessions/{session_id}/provider/accept-differences",
            method="post",
            cls="mt-2",
        ),
        cls="mt-3 rounded-xl border border-amber-200 bg-amber-50 p-4",
        data_provider_accept="1",
    )


def _session_provider_id(session: dict[str, Any]) -> str:
    provider_id = str(session.get("active_factor_id") or "").strip()
    if provider_id:
        return provider_id
    panel = thread_view(session)
    for card in reversed(panel["cards"]):
        if isinstance(card, dict) and card.get("stage") == "wind_tunnel":
            return str(card.get("provider_id") or "").strip()
    return ""


async def accept_differences_response(session_id: str, req: Request) -> Any:
    """Validate admin/login scope, accept minor differences and report in chat."""
    from quantide.data.datasets.registry import ProviderRegistryError
    from quantide.service.provider_service import accept_provider_differences

    if not req.scope.get("user_is_admin"):
        return StarletteResponse("Forbidden", status_code=403)
    session = get_session(session_id)
    if session is None or _kind_of(session) != "data_provider":
        return RedirectResponse("/factors/studio/", status_code=303)
    provider_id = _session_provider_id(session)
    if not provider_id:
        append_message(
            session_id,
            "assistant",
            "接受失败：当前会话尚未记录任何数据源标识（provider_id）。",
        )
        return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)
    try:
        outcome = await asyncio.to_thread(accept_provider_differences, provider_id)
        diff_count = sum(
            int((check.details.get("difference_summary") or {}).get("diff_count") or 0)
            for check in outcome.report.checks
            if check.layer == "L2" and check.status.value == "FAIL"
        )
        message = (
            f"已确认接受 {provider_id} 的轻微跨源取整差异（共 {diff_count} 行差异），"
            "并注册为「已接受轻微差异」；"
            "源码、声明能力、样本集或校验器任一变化都会立即失效为 STALE。"
        )
    except (ProviderRegistryError, ValueError) as exc:
        message = f"接受失败：{exc}"
    append_message(session_id, "assistant", message)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


__all__ = ["accept_differences_response", "provider_accept_panel"]
