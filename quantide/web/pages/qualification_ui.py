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


def qualification_badge(verdict: QualificationVerdict, *, target_id: str = "strategy") -> Any:
    """Render one qualification badge with a stable element id for page tests."""
    tone = _TONES.get(verdict.status, _TONES["UNVERIFIED"])
    return Span(
        f"{verdict.status} · {qualification_label(verdict.status)}",
        id=f"strategy_qualification_badge_{target_id}",
        cls=f"inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs "
        f"font-semibold {tone}",
        title=verdict.reason or verdict.status,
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
            P("实现资格：无法核对（身份未确认）", cls="text-xs text-amber-700"),
            P(error, cls="text-xs text-gray-500"),
            cls="rounded-lg border border-amber-200 bg-amber-50 p-3",
            id="strategy_qualification",
        )
    detail = verdict.reason or "该实现的认证身份未包含普通参数、区间、本金、费用或行情刷新。"
    return Div(
        P(
            Span("实现资格 ", cls="text-xs text-gray-500"),
            qualification_badge(verdict, target_id=target_id),
            cls="mb-1",
        ),
        P(detail, cls="text-xs text-gray-600"),
        P(
            "实现资格只认证策略实现与外部自定义因子源码；能否转入仿真仍由该次回测的执行门禁决定。",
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
        return Span("资格未知", cls="text-xs text-amber-700")
    return qualification_badge(verdict, target_id=name)


def strategy_qualification_card(name: str, strategy_class: Any, config: Any) -> Any:
    """Render the qualification card for a strategy detail page, failing closed."""
    try:
        verdict = _qualification_for_class(strategy_class, config)
    except Exception as exc:
        return qualification_card(None, target_id=name, error=f"无法核对实现资格：{exc}")
    return qualification_card(verdict, target_id=name)


__all__ = [
    "qualification_badge",
    "qualification_card",
    "qualification_cell",
    "strategy_qualification_card",
]
