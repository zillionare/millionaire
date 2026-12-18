"""Plain-language paused-account banner for the trade page."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fasthtml.common import A, Button, Div, Form, Input, P


def _verify_link(info: dict[str, Any]) -> str:
    name = quote(str(info.get("strategy_name") or "").strip(), safe="")
    if not name:
        return "/strategy/"
    source = quote(str(info.get("source_backtest_portfolio_id") or ""), safe="")
    scope = f"&verify_run={source}" if source else ""
    return f"/strategy/?verify={name}{scope}#qualification-{name}"


def _pause_action(info: dict[str, Any]) -> Any:
    action = info.get("action")
    if action == "restart":
        return Form(
            Input(type="hidden", name="runtime_id", value=str(info.get("runtime_id") or "")),
            Button("重新启动", type="submit", cls="q-btn q-btn--sm q-btn--ghost"),
            method="post",
            action="/trade/restart-runtime",
        )
    if action == "verify":
        return A(
            "去验证",
            href=_verify_link(info),
            cls="q-btn q-btn--sm q-btn--ghost",
        )
    return None


def paper_pause_banner(info: dict[str, Any] | None) -> Any:
    """Render one non-blocking banner; omit actions when there is none to take."""
    if not info:
        return None
    action = _pause_action(info)
    reason = str(info.get("reason") or "")
    if "不会产生新的交易" not in reason:
        reason = "这个仿真账户的策略目前没有在运行，不会产生新的交易。原因：" + reason
    return Div(
        P(reason, cls="text-sm text-amber-900"),
        action,
        id="paper-pause-banner",
        role="alert",
        cls=(
            "mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg "
            "border border-amber-200 bg-amber-50 px-4 py-3"
        ),
    )


__all__ = ["paper_pause_banner"]
