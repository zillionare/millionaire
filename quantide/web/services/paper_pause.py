"""Explain why a paper account's strategy is not running, in plain language.

Restart restoration can leave a paper strategy paused (blocked) when its
implementation qualification no longer matches.  The trade page uses this
module to turn that state into the three user-facing cases: a built-in strategy
that only needs a restart after a program upgrade, a user or external-factor
strategy that must be re-verified, and any other block (for example risk
control) that only needs its reason shown.
"""

from __future__ import annotations

from typing import Any

BUILTIN_UPGRADE_REASON = (
    "这个仿真账户的策略目前没有在运行，不会产生新的交易。"
    "原因：程序刚升级，需要重新启动这条策略。"
    "这是系统自带策略，已经过官方验证，升级后无需再做策略验证。"
)
VERIFICATION_REQUIRED_REASON = (
    "这个仿真账户的策略目前没有在运行，不会产生新的交易。"
    "原因：策略或自定义因子的内容和上次验证时不一样了，需要重新做一次策略验证后才能继续。"
)
STOPPED_REASON = "这个仿真账户的策略目前没有在运行，不会产生新的交易。原因：这条策略已被停止。"


def _runtime_spec(runtime_id: str) -> dict[str, Any]:
    from quantide.service.strategy_runtime import strategy_runtime_manager

    specs = getattr(strategy_runtime_manager, "_runtime_specs", {}) or {}
    spec = specs.get(runtime_id)
    return dict(spec) if isinstance(spec, dict) else {}


def _gate_pause_kind(strategy_name: str, config: dict[str, Any]) -> str:
    """Classify a gate block without trusting any stored English status text."""
    from quantide.service import strategy_gate as sg
    from quantide.service.strategy_origin import classify_origin
    from quantide.service.strategy_qualification import qualification_for

    if not strategy_name:
        return "other"
    try:
        strategy_cls = sg.resolve_strategy(strategy_name)
    except ValueError:
        return "other"
    try:
        verdict = qualification_for(strategy_cls, config=config)
    except Exception:
        return "other"
    builtin = classify_origin(strategy_cls).builtin
    external = tuple(getattr(verdict, "external_factors", ()) or ())
    if verdict.qualified and builtin and not external:
        return "builtin_upgrade"
    if not verdict.qualified and (external or not builtin):
        return "verification_required"
    return "other"


def _find_row(rows: list[dict[str, Any]], portfolio_id: str) -> dict[str, Any] | None:
    """Prefer the strategy's own runtime row over the idle account-level row."""
    active: dict[str, Any] | None = None
    for item in rows:
        if (
            str(item.get("mode") or "") != "paper"
            or str(item.get("portfolio_id") or "") != portfolio_id
            or not item.get("runtime_id")
        ):
            continue
        if str(item.get("strategy_id") or ""):
            return item
        if active is None:
            active = item
    return active


def _gate_pause(row: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    strategy_name = str(row.get("strategy_name") or spec.get("strategy_name") or "")
    config = dict(spec.get("config") or {})
    reason_text = str(spec.get("block_reason") or row.get("alert_text") or row.get("error") or "")
    info: dict[str, Any] = {
        "runtime_id": str(row.get("runtime_id") or ""),
        "status": str(row.get("status") or ""),
        "strategy_name": strategy_name,
        "source_backtest_portfolio_id": row.get("source_backtest_portfolio_id")
        or spec.get("source_backtest_portfolio_id"),
        "scope": "gate",
    }
    kind = _gate_pause_kind(strategy_name, config)
    if kind == "builtin_upgrade":
        info.update(kind=kind, reason=BUILTIN_UPGRADE_REASON, action="restart")
    elif kind == "verification_required":
        info.update(kind=kind, reason=VERIFICATION_REQUIRED_REASON, action="verify")
    else:
        info.update(kind="other", reason=reason_text or STOPPED_REASON, action=None)
    return info


def _other_pause(row: dict[str, Any], spec: dict[str, Any], scope: str) -> dict[str, Any]:
    reason_text = str(spec.get("block_reason") or row.get("alert_text") or row.get("error") or "")
    status = str(row.get("status") or "").lower()
    if not reason_text and status == "stopped":
        reason_text = STOPPED_REASON
    if not reason_text:
        reason_text = (
            f"这个仿真账户的策略目前没有在运行，不会产生新的交易。原因：{scope or '待确认'}。"
        )
    return {
        "runtime_id": str(row.get("runtime_id") or ""),
        "status": status,
        "strategy_name": str(row.get("strategy_name") or spec.get("strategy_name") or ""),
        "scope": scope,
        "kind": "other",
        "reason": reason_text,
        "action": None,
    }


def paper_pause_info(portfolio_id: str) -> dict[str, Any] | None:
    """Return pause details for one paper portfolio, or ``None`` if it is running."""
    from quantide.service.strategy_runtime import strategy_runtime_manager

    if not portfolio_id:
        return None
    try:
        rows = strategy_runtime_manager.list_runtime_rows()
    except Exception:
        return None
    row = _find_row(rows, portfolio_id)
    if row is None:
        return None
    status = str(row.get("status") or "").lower()
    if status not in {"blocked", "stopped", "failed"}:
        return None
    spec = _runtime_spec(str(row.get("runtime_id") or ""))
    scope = str(spec.get("block_scope") or row.get("blocked_scope") or "")
    if scope == "gate":
        return _gate_pause(row, spec)
    return _other_pause(row, spec, scope)


__all__ = [
    "BUILTIN_UPGRADE_REASON",
    "STOPPED_REASON",
    "VERIFICATION_REQUIRED_REASON",
    "paper_pause_info",
]
