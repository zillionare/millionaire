"""Implementation qualification badge, kept apart from the execution gate.

Qualification says whether a strategy *implementation* (and its external custom
factor sources) is trusted; the execution gate still decides whether this exact
run may enter paper trading.  The two badges render side by side and never
substitute for each other.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import A, Button, Div, Form, P, Span
from starlette.requests import Request

from quantide.service.strategy_qualification import QualificationVerdict, qualification_label
from quantide.web.pages.strategy_routes import rt

_TONES = {
    "RELEASE_QUALIFIED": "bg-emerald-50 text-emerald-700 border-emerald-200",
    "QUALIFIED": "bg-emerald-50 text-emerald-700 border-emerald-200",
    "UNVERIFIED": "bg-gray-50 text-gray-500 border-gray-200",
    "FAIL": "bg-red-50 text-red-700 border-red-200",
    "STALE": "bg-slate-100 text-slate-700 border-slate-300",
    "UNRESOLVED": "bg-amber-50 text-amber-700 border-amber-200",
}


def _explanation(verdict: QualificationVerdict) -> str:
    if verdict.reason:
        return verdict.reason
    if verdict.status == "RELEASE_QUALIFIED":
        return "这是系统自带策略，已经过官方验证，无需在本地再做策略验证。"
    if verdict.status == "QUALIFIED":
        return "当前策略和所用的自定义因子已通过本地策略验证。"
    return "请在回测报告中查看策略验证的检查结果。"


def qualification_badge(verdict: QualificationVerdict, *, target_id: str = "strategy") -> Any:
    """Render one qualification badge with a stable element id for page tests."""
    tone = _TONES.get(verdict.status, _TONES["UNVERIFIED"])
    return Span(
        qualification_label(verdict.status),
        data_status=verdict.status,
        id=f"strategy_qualification_badge_{target_id}",
        cls=f"inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs "
        f"font-semibold {tone}",
        title=_explanation(verdict),
    )


def qualification_card(
    verdict: QualificationVerdict | None,
    *,
    target_id: str = "strategy",
    error: str = "",
) -> Any:
    """Render the implementation qualification card (never a paper PASS)."""
    if verdict is None:
        return Div(
            P("策略验证：无法验证", cls="text-xs text-amber-700"),
            P(error, cls="text-xs text-gray-500"),
            cls="rounded-lg border border-amber-200 bg-amber-50 p-3",
            id="strategy_qualification",
        )
    return Div(
        P(
            Span("策略验证：", cls="text-xs text-gray-500"),
            qualification_badge(verdict, target_id=target_id),
            cls="mb-1",
        ),
        P(_explanation(verdict), cls="text-xs text-gray-600"),
        P(
            "策略验证检查的是策略代码有没有错误，不预测收益，也不保证盈利。",
            cls="text-xs text-gray-500 mt-1",
        ),
        cls="mt-4 rounded-lg border border-gray-200 bg-white p-3",
        id="strategy_qualification",
    )


def _qualification_for_class(strategy_class: Any, config: dict[str, Any] | None) -> Any:
    from quantide.service.strategy_qualification import qualification_for

    return qualification_for(strategy_class, config=config)


def qualification_cell(name: str, strategy_class: Any) -> Any:
    """Compact implementation-qualification badge for one strategy list row."""
    try:
        verdict = _qualification_for_class(strategy_class, None)
    except Exception:
        return Span(
            "无法验证", title="请检查策略和因子文件后重新扫描。", cls="text-xs text-amber-700"
        )
    label = {"UNVERIFIED": "验证", "STALE": "重新验证", "FAIL": "重新验证"}.get(verdict.status)
    return Div(
        qualification_badge(verdict, target_id=name),
        Button(
            label,
            type="button",
            title="选择已完成的回测，验证当前策略代码和所选因子",
            cls="q-btn q-btn--sm q-btn--ghost",
            hx_get=f"/strategy/{name}/verification",
            hx_target="#modal-container",
        )
        if label
        else None,
        id=f"qualification-{name}",
        cls="strategy-actions flex items-center gap-1",
    )


def _verification_choice(run: Any, cls: type, default_identity: str) -> Any:
    pid = run.portfolio_id
    path = f"/strategy/backtest/{pid}/gate/check"
    current = _qualification_for_class(cls, run.config)
    if current.qualified:
        return Div(
            A(
                f"{run.start_date} ～ {run.end_date}",
                href=f"/strategy/backtest/{pid}",
                cls="text-sm",
            ),
            qualification_badge(current, target_id=pid),
            cls="flex items-center justify-between gap-2 py-3 border-b",
        )
    same = current.fingerprint == default_identity
    return Form(
        Div(
            A(
                f"{run.start_date} ～ {run.end_date}",
                href=f"/strategy/backtest/{pid}",
                cls="text-sm underline",
            ),
            P(
                f"{pid[:8]} · {run.interval} · "
                + ("与列表验证范围一致" if same else "因子不同，仅验证本次组合"),
                cls="text-xs text-gray-500",
            ),
        ),
        Button("开始验证", type="submit", cls="q-btn q-btn--sm"),
        method="post",
        action=path,
        hx_post=f"{path}?view=list",
        hx_target="#verification-choices",
        hx_disabled_elt="#verification-choices button",
        cls="flex items-center justify-between gap-2 py-3 border-b",
    )


def _verification_choices(name: str, cls: type) -> list[Any]:
    from quantide.core.enums import BrokerKind
    from quantide.data.sqlite import db
    from quantide.service.strategy_runtime import strategy_runtime_manager

    history = db.get_portfolios_by_strategy(name)
    if history.is_empty():
        return []
    identity = _qualification_for_class(cls, None).fingerprint
    choices = []
    for row in history.sort("start", descending=True).iter_rows(named=True):
        if row.get("kind") not in (BrokerKind.BACKTEST, BrokerKind.BACKTEST.value):
            continue
        run = strategy_runtime_manager.get_backtest_run_or_resolve(row["portfolio_id"])
        if run and run.strategy_name == name and run.status == "finished":
            choices.append(_verification_choice(run, cls, identity))
    return choices


@rt("/{name}/verification")
def verification_dialog(req: Request, name: str) -> Any:
    """Let the user explicitly choose which completed run supplies the replay inputs."""
    from quantide.service.discovery import strategy_loader
    from quantide.web.pages.strategy_format import (
        _strategy_dialog_modal,
        _strategy_display_name,
        strategy_close_button,
    )

    cls = strategy_loader.load_from_cache().get(name)
    if cls is None:
        return P("未找到策略，请刷新策略列表。", role="alert")
    choices = _verification_choices(name, cls)
    return _strategy_dialog_modal(
        f"策略验证 · {_strategy_display_name(name, cls)}",
        Div(
            P(
                "选择一次已完成的回测，使用其参数、因子和本地行情验证当前策略。不会启动仿真。"
                if choices
                else "还没有成功完成的回测。请先运行回测，再回到策略列表验证。",
                cls="text-sm text-gray-600 mb-2",
            ),
            *choices,
            Button(
                "运行回测",
                type="button",
                cls="q-btn q-btn--sm mt-3",
                hx_get=f"/strategy/{name}/backtest/modal",
                hx_target="#modal-container",
            ),
            id="verification-choices",
        ),
        strategy_close_button(cls="q-btn q-btn--ghost"),
        modal_id="strategy-verification-modal",
        width_cls="max-w-2xl",
    )


def verification_progress(portfolio_id: str, job: Any) -> Any:
    """Poll one submitted run and refresh the list's default qualification separately."""
    from quantide.service.discovery import strategy_loader
    from quantide.service.strategy_gate_jobs import ACTIVE_JOB_STATUSES
    from quantide.service.strategy_runtime import strategy_runtime_manager
    from quantide.web.pages.strategy_report_views import _gate_job_status_line

    if job is None:
        return P("验证任务已结束或服务已重启，请刷新策略列表查看。", role="status")
    if job.status in ACTIVE_JOB_STATUSES:
        return Div(
            _gate_job_status_line(job, ""),
            role="status",
            hx_get=f"/strategy/backtest/{portfolio_id}/gate/status?view=list",
            hx_trigger="every 1s",
            hx_swap="outerHTML",
        )
    result = Div(
        _gate_job_status_line(job, ""),
        A(
            "查看回测报告",
            href=f"/strategy/backtest/{portfolio_id}#strategy_gate",
            cls="text-sm underline",
        ),
        role="status",
    )
    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    if run is None:
        return result
    cls = strategy_loader.load_from_cache().get(run.strategy_name)
    if cls is None:
        return result
    cell = qualification_cell(run.strategy_name, cls)
    cell.attrs["hx-swap-oob"] = "outerHTML"
    return result, cell


def strategy_qualification_card(name: str, strategy_class: Any, config: Any) -> Any:
    """Render the qualification card for a strategy detail page, failing closed."""
    try:
        verdict = _qualification_for_class(strategy_class, config)
    except Exception as exc:
        return qualification_card(None, target_id=name, error=f"无法读取验证结果：{exc}")
    return qualification_card(verdict, target_id=name)


__all__ = [
    "qualification_badge",
    "qualification_card",
    "qualification_cell",
    "strategy_qualification_card",
]
