"""Implementation qualification badge, kept apart from the execution gate.

Qualification says whether a strategy *implementation* (and its external custom
factor sources) is trusted; the execution gate still decides whether this exact
run may enter paper trading.  The two badges render side by side and never
substitute for each other.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import Div, P, Span

from quantide.service.strategy_qualification import QualificationVerdict, qualification_label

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
        return "这个内置策略已通过官方风洞验证，无需在本地重复验证。"
    if verdict.status == "QUALIFIED":
        return "当前策略和所用的自定义因子已通过本地策略风洞验证。"
    return "请在回测报告中查看策略风洞的检查结果。"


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
            P("风洞验证：无法验证", cls="text-xs text-amber-700"),
            P(error, cls="text-xs text-gray-500"),
            cls="rounded-lg border border-amber-200 bg-amber-50 p-3",
            id="strategy_qualification",
        )
    return Div(
        P(
            Span("风洞验证：", cls="text-xs text-gray-500"),
            qualification_badge(verdict, target_id=target_id),
            cls="mb-1",
        ),
        P(_explanation(verdict), cls="text-xs text-gray-600"),
        P(
            "风洞检查的是策略代码和因子，不预测收益，也不保证盈利。",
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
    return qualification_badge(verdict, target_id=name)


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
