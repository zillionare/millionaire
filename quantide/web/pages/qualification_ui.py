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


def _qualification_for_class(
    strategy_class: Any, config: dict[str, Any] | None
) -> QualificationVerdict:
    from quantide.service.strategy_qualification import default_qualification, qualification_for

    if config is None:
        return default_qualification(strategy_class)
    return qualification_for(strategy_class, config=config)


def qualification_cell(name: str, strategy_class: Any) -> Any:
    """Compact implementation-qualification badge for one strategy list row."""
    try:
        verdict = _qualification_for_class(strategy_class, None)
    except Exception:
        return Span(
            "无法验证", title="请检查策略和因子文件后重新扫描。", cls="text-xs text-amber-700"
        )
    if verdict.actionable:
        status = Button(
            qualification_label(verdict.status),
            id=f"strategy_qualification_badge_{name}",
            data_status=verdict.status,
            type="button",
            title="选择已完成的回测，验证默认策略。自定义因子组合请从对应回测报告进入。",
            cls="q-btn q-btn--sm q-btn--ghost",
            hx_get=f"/strategy/{name}/verification",
            hx_target="#modal-container",
        )
    else:
        status = qualification_badge(verdict, target_id=name)
    return Div(
        status,
        id=f"qualification-{name}",
        cls="strategy-actions flex items-center gap-1",
    )


def _verification_choice(run: Any, verdict: QualificationVerdict) -> Any:
    pid = run.portfolio_id
    path = f"/strategy/backtest/{pid}/gate/check"
    scope = (
        "自定义因子：" + "、".join(verdict.external_factors)
        if verdict.external_factors
        else "策略代码"
    )
    return Form(
        Div(
            A(
                f"{run.start_date} ～ {run.end_date}",
                href=f"/strategy/backtest/{pid}",
                cls="text-sm underline",
            ),
            P(
                f"{pid[:8]} · {run.interval} · {scope}",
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


def _completed_runs(name: str, portfolio_id: str) -> list[Any]:
    from quantide.core.enums import BrokerKind
    from quantide.data.sqlite import db
    from quantide.service.strategy_runtime import strategy_runtime_manager

    history = db.get_portfolios_by_strategy(name)
    if history.is_empty():
        return []
    runs = []
    for row in history.sort("start", descending=True).iter_rows(named=True):
        if row.get("kind") not in (BrokerKind.BACKTEST, BrokerKind.BACKTEST.value):
            continue
        if portfolio_id and row["portfolio_id"] != portfolio_id:
            continue
        run = strategy_runtime_manager.get_backtest_run_or_resolve(row["portfolio_id"])
        if run and run.strategy_name == name and run.status == "finished":
            runs.append(run)
    return runs


def _verification_choices(
    name: str, cls: type, *, portfolio_id: str, include_custom: bool
) -> list[Any]:
    default = _qualification_for_class(cls, None)
    if not include_custom and not default.actionable:
        return [qualification_card(default, target_id="verification-default")]
    choices = []
    for run in _completed_runs(name, portfolio_id):
        current = _qualification_for_class(cls, run.config or {})
        if not include_custom and current.fingerprint != default.fingerprint:
            continue
        if current.actionable:
            choices.append(_verification_choice(run, current))
        elif portfolio_id:
            return [qualification_card(current, target_id="verification-run")]
    if choices:
        choices.insert(0, P("使用回测参数、因子和本地行情验证当前策略。不会启动仿真。"))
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
    portfolio_id = req.query_params.get("verify_run", "")
    include_custom = bool(portfolio_id or req.query_params.get("verify") == name)
    choices = _verification_choices(
        name, cls, portfolio_id=portfolio_id, include_custom=include_custom
    )
    if not choices:
        choices = [P("没有符合验证范围的已完成回测。请先在策略列表完成对应组合的回测。")]
    scope = "回测组合" if portfolio_id else "策略" if include_custom else "默认策略"
    return _strategy_dialog_modal(
        f"风洞验证 · {_strategy_display_name(name, cls)} · {scope}",
        Div(
            *choices,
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
        verdict = _qualification_for_class(
            strategy_class, config if config and config.get("features") else None
        )
    except Exception as exc:
        return qualification_card(None, target_id=name, error=f"无法读取验证结果：{exc}")
    return qualification_card(verdict, target_id=name)


__all__ = [
    "qualification_badge",
    "qualification_card",
    "qualification_cell",
    "strategy_qualification_card",
]
