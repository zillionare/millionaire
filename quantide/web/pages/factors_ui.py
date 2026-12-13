"""Shared factor page labels and number formatting."""

from __future__ import annotations

import math
from typing import Any

from fasthtml.common import Div, P, Span, Td, Tr

from quantide.core.market_values import datetime_or_none
from quantide.factors.metadata import FactorDefinition
from quantide.factors.research import summarize_ic

LOOKBACK_LABELS = {"1y": "1 年", "3y": "3 年", "5y": "5 年", "all": "全部"}
PRICE_LABELS = {"open": "开盘价", "close": "收盘价"}
STATUS_LABELS = {
    "normal": "正常",
    "uninitialized": "未建立",
    "calculating": "计算中",
    "stale_data": "行情已更新，待跟踪",
    "source_unavailable": "来源版本不可用，待跟踪",
    "failed": "计算失败",
    "insufficient": "数据不足",
    "interrupted": "已中断",
    "disabled": "已关闭",
}


def status_badge(status: str) -> Span:
    tone = {
        "normal": "bg-green-50 text-green-700",
        "failed": "bg-red-50 text-red-700",
        "calculating": "bg-gray-100 text-gray-700",
        "stale_data": "bg-amber-50 text-amber-700",
        "source_unavailable": "bg-amber-50 text-amber-700",
        "insufficient": "bg-amber-50 text-amber-700",
        "disabled": "bg-gray-100 text-gray-600",
    }.get(status, "bg-gray-100 text-gray-600")
    return Span(STATUS_LABELS.get(status, status), cls=f"rounded-full px-2 py-1 text-xs {tone}")


def fmt_number(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):+.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def fmt_percent(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "—"


def historical_direction(mean: float | None) -> str:
    """Describe the observed sign, not significance or a portfolio instruction."""
    if mean is None or not math.isfinite(mean):
        return "—"
    if round(mean, 4) == 0:
        return "接近零"
    return "正向" if mean > 0 else "反向"


def high_minus_low(deciles: dict[str, Any]) -> float | None:
    """Use common dates, retaining compatibility with low-minus-high snapshots."""
    low, high = deciles.get("d1_mean_common"), deciles.get("d10_mean_common")
    stored = deciles.get("d1_minus_d10")
    try:
        if low is not None and high is not None:
            value = float(high) - float(low)
        elif stored is not None:
            value = -float(stored)
        else:
            return None
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value or 0.0


def direction_summary(meta: FactorDefinition, snapshot: dict[str, Any]) -> Div:
    """Separate the factor definition from the observed sign in this snapshot."""
    metrics = snapshot.get("primary_metrics") or {}
    rank = metrics.get("rank_ic") or {}
    direction = historical_direction(rank.get("mean"))
    holding = metrics.get("holding_days") or snapshot.get("primary_holding_days")
    horizon = f"（持有 {holding} 日）" if holding else ""
    definition = {"positive": "正向", "negative": "反向", "nonlinear": "非线性"}
    return Div(
        P(f"定义含义：{meta.principle}", cls="text-sm text-gray-700"),
        P(
            f"定义方向：{definition.get(meta.direction, '未指定')}　"
            f"历史预测方向{horizon}：{direction}　RankIC {fmt_number(rank.get('mean'))}",
            cls="text-sm font-medium text-gray-900",
        ),
        P(
            "历史方向只描述样本内的排名关系，不代表未来表现。"
            "LightGBM 可直接使用原始方向，无需因负 RankIC 取反；增量价值需用样本外消融验证。",
            cls="text-xs leading-5 text-gray-600",
        ),
        cls="card space-y-2 p-4",
    )


def yearly_rows(daily_ic: list[dict[str, Any]]) -> list[Any]:
    """Show the primary horizon's direction alongside each year's sample size."""
    by_year: dict[str, list[float]] = {}
    for point in daily_ic:
        day = str(point.get("date") or "")
        if len(day) >= 4:
            by_year.setdefault(day[:4], []).append(float(point["ic"]))
    rows = []
    for year, values in sorted(by_year.items()):
        summary = summarize_ic(values)
        rows.append(
            Tr(
                Td(year),
                Td(fmt_number(summary.mean)),
                Td(historical_direction(summary.mean)),
                Td(fmt_number(summary.t_naive, 2)),
                Td(str(summary.n_days)),
            )
        )
    return rows


def fmt_time(value: Any) -> str:
    parsed = datetime_or_none(value)
    return parsed.strftime("%Y-%m-%d %H:%M") if parsed else "—"
