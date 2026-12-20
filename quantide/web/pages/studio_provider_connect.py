"""AI Studio handoff after a provider passes the wind tunnel and registers.

The model never enables a provider or syncs data anymore.  Once registration is
recorded, the page asks the user to choose "立即接入" (run the transactional
preview + factor rebase + enable + append sync) or "稍后切换" (defer, then use
系统维护 → 数据源 → 自定义数据源 later).  Missing required data disables the
connect action and explains why; a missing ST column only warns.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fasthtml.common import Button as ActionButton
from fasthtml.common import Div, Form, Input, P
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.service.ai_studio_store import append_message
from quantide.web.pages.studio_provider_common import (
    is_data_provider,
    provider_session_id,
    provider_status,
)

if TYPE_CHECKING:
    from quantide.web.application import RouteRegistrar

_SUBMIT_GUARD = "this.querySelectorAll('button').forEach(function(b){b.disabled=true;});"


def _provider_id(session: dict[str, Any], cards: list[dict[str, Any]]) -> str:
    active = str(session.get("active_factor_id") or "").strip()
    if active:
        return active
    for card in reversed(cards):
        if isinstance(card, dict) and card.get("stage") in {"wind_tunnel", "register"}:
            provider_id = str(card.get("provider_id") or "").strip()
            if provider_id:
                return provider_id
    return ""


def _preview_blocker(preview: dict[str, Any]) -> str:
    if str(preview.get("status") or "") != "ok":
        return str(preview.get("message") or "Provider 预检失败")
    coverage = preview.get("coverage")
    if not isinstance(coverage, dict):
        return "Provider 预检未返回覆盖结论"
    if coverage.get("approved") is not True:
        from quantide.data.datasets.provider_coverage import blocking_text

        return blocking_text(coverage) or "必需数据覆盖不完整，不能接入"
    factor = preview.get("factor")
    if not isinstance(factor, dict):
        return "Provider 预检未返回复权换算结论"
    if factor.get("ok") is not True:
        return str(factor.get("error") or "重叠复权因子换算预检失败，不能接入")
    return ""


def _preview_warnings(preview: dict[str, Any]) -> list[str]:
    coverage = preview.get("coverage")
    if not isinstance(coverage, dict):
        return []
    return [str(item) for item in coverage.get("warning_texts") or [] if str(item)]


def _connect_form(session_id: str, provider_id: str, *, disabled: bool = False) -> Any:
    return Form(
        Input(type="hidden", name="provider_id", value=provider_id),
        ActionButton(
            "立即接入",
            type="submit",
            cls="q-btn q-btn--sm q-btn--ghost",
            disabled=disabled,
        ),
        action=f"/factors/studio/sessions/{session_id}/provider/connect",
        method="post",
        onsubmit=_SUBMIT_GUARD,
        cls="inline-flex",
        data_provider_connect_form="1",
    )


def _defer_form(session_id: str, provider_id: str) -> Any:
    return Form(
        Input(type="hidden", name="provider_id", value=provider_id),
        ActionButton(
            "稍后切换",
            type="submit",
            cls="q-btn q-btn--sm q-btn--ghost",
        ),
        action=f"/factors/studio/sessions/{session_id}/provider/defer",
        method="post",
        onsubmit=_SUBMIT_GUARD,
        cls="inline-flex",
        data_provider_defer_form="1",
    )


def provider_connect_panel(
    session: dict[str, Any], cards: list[dict[str, Any]], running: bool
) -> Any:
    """Offer 立即接入 / 稍后切换 after registration, with preflight guidance."""
    if running or not is_data_provider(session):
        return None
    provider_id = _provider_id(session, cards)
    if not provider_id:
        return None
    if provider_status(provider_id) not in {"PASS", "ACCEPTED"}:
        return None
    from quantide.service import provider_switch

    try:
        latest = provider_switch.latest_switch(provider_id)
    except Exception:
        latest = None
    if latest and latest.get("status") in {"succeeded", "deferred"}:
        return None
    session_id = str(session["session_id"])
    if latest and latest.get("status") == "running":
        return Div(
            P(
                f"正在切换 {provider_id}…请等待当前任务结束，不要重复提交。",
                cls="text-sm text-gray-700",
            ),
            cls="mt-3 rounded-xl border border-gray-200 bg-gray-50 p-4",
            data_provider_connect="1",
            data_provider_connect_running="1",
        )
    preview = provider_switch.preview_provider(provider_id, use_cache=True)
    warnings = _preview_warnings(preview)
    blocker = _preview_blocker(preview)
    items: list[Any] = [
        P(
            f"{provider_id} 已通过风洞并完成注册。是否立即接入？",
            cls="text-sm font-medium text-gray-900",
        )
    ]
    items.extend(
        P(text, cls="mt-1 text-sm text-amber-800", data_provider_connect_warning="1")
        for text in warnings
    )
    if latest and latest.get("status") == "failed" and latest.get("error"):
        items.append(
            P(
                f"上次切换失败：{latest['error']}",
                cls="mt-1 text-sm text-red-700",
                data_provider_connect_error="1",
            )
        )
    if blocker:
        items.append(
            P(
                f"不能接入：{blocker}",
                cls="mt-1 text-sm text-red-700",
                data_provider_blocker="1",
            )
        )
        actions: list[Any] = []
    else:
        actions = [_connect_form(session_id, provider_id)]
    actions.append(_defer_form(session_id, provider_id))
    items.append(Div(*actions, cls="mt-3 flex flex-wrap items-center gap-2"))
    return Div(
        *items,
        cls="mt-3 rounded-xl border border-sky-200 bg-sky-50 p-4",
        data_provider_connect="1",
    )


def _outcome_message(provider_id: str, record: dict[str, Any]) -> str:
    if record.get("status") != "succeeded":
        message = f"接入失败：{record.get('error') or '未知原因'}"
        if record.get("rolled_back"):
            message += "；已回滚注册表与复权因子改动"
        return message
    factor = record.get("factor_rebase")
    assets = factor.get("assets") if isinstance(factor, dict) else []
    rewritten = [
        f"{item.get('asset')}×{float(item.get('multiplier', 1.0)):.8g}"
        for item in assets or []
        if isinstance(item, dict) and item.get("asset")
    ]
    parts = [f"已接入 {provider_id}"]
    if rewritten:
        parts.append("复权因子已换算：" + "、".join(rewritten))
    sync = record.get("sync_task")
    if isinstance(sync, dict) and sync.get("task_id"):
        verb = "已启动仅追加新数据的同步任务" if sync.get("launched") else "已创建待运行同步任务"
        parts.append(f"{verb} {sync['task_id']}")
    coverage = record.get("coverage")
    warnings = coverage.get("warning_texts") if isinstance(coverage, dict) else []
    if warnings:
        parts.append("提示：" + "；".join(str(item) for item in warnings))
    return "；".join(parts) + "。"


async def connect_response(session_id: str, req: Request) -> Any:
    """Run the transactional switch for the session's registered provider."""
    from quantide.service import provider_switch

    provider_id, response = provider_session_id(session_id, req, failure="接入失败")
    if response is not None:
        return response
    assert provider_id is not None
    try:
        record = await asyncio.to_thread(provider_switch.connect_provider, provider_id)
        message = _outcome_message(provider_id, record)
    except Exception as exc:  # surface a concrete, retryable reason in chat
        message = f"接入失败：{type(exc).__name__}: {exc}"
    finally:
        provider_switch.clear_preview_cache()
    append_message(session_id, "assistant", message)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


async def defer_response(session_id: str, req: Request) -> Any:
    """Record "稍后切换" without enabling anything."""
    from quantide.service import provider_switch

    provider_id, response = provider_session_id(
        session_id,
        req,
        failure="稍后切换失败",
        missing_message="稍后切换失败：缺少 provider_id。",
    )
    if response is not None:
        return response
    assert provider_id is not None
    try:
        await asyncio.to_thread(provider_switch.defer_provider, provider_id)
        message = (
            f"已选择稍后切换 {provider_id}，当前未启用也不会写入数据。"
            "之后可在「系统维护 → 数据源 → 自定义数据源」点击「接入」或「切换」继续。"
        )
    except Exception as exc:
        message = f"稍后切换失败：{type(exc).__name__}: {exc}"
    append_message(session_id, "assistant", message)
    return RedirectResponse(f"/factors/studio/?session_id={session_id}", status_code=303)


def register_provider_routes(rt: RouteRegistrar) -> None:
    """Register AI Studio provider switch routes on the studio app."""

    @rt("/sessions/{session_id}/provider/connect", methods=["POST"])
    async def connect_provider_route(session_id: str, req: Request) -> Any:
        return await connect_response(session_id, req)

    @rt("/sessions/{session_id}/provider/defer", methods=["POST"])
    async def defer_provider_route(session_id: str, req: Request) -> Any:
        return await defer_response(session_id, req)


__all__ = [
    "connect_response",
    "defer_response",
    "provider_connect_panel",
    "register_provider_routes",
]
