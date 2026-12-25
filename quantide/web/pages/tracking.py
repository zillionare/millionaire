"""影子运行（dry-run）与仿真/实盘账户的净值、选股对照页。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    H2,
    A,
    Button,
    Div,
    Form,
    Script,
    Span,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
)
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.service.strategy_tracking import tracking_store
from quantide.web.application import fast_app
from quantide.web.layouts.main import MainLayout
from quantide.web.layouts.response import render_layout
from quantide.web.theme import ECHARTS_SRC, AppTheme

tracking_app, rt = fast_app(hdrs=AppTheme.headers())

_NAV_VIEW = "nav"
_SIGNAL_VIEW = "signals"


def _append_tracking_table_rows(
    actual: Mapping[str, float],
    dates: Sequence[str],
    shadow: Mapping[str, float],
    table_rows: list[Any],
) -> None:
    """Append tracking table rows."""
    for day in dates:
        table_rows.append(
            Tr(
                Td(day),
                Td(f"{shadow[day]:,.2f}" if day in shadow else "-", cls="text-right"),
                Td(f"{actual[day]:,.2f}" if day in actual else "-", cls="text-right"),
                Td(
                    f"{shadow[day] - actual[day]:,.2f}" if day in shadow and day in actual else "-",
                    cls="text-right",
                ),
            )
        )


def _series(rows: list[dict[str, Any]], source: str) -> dict[str, float]:
    return {
        str(row["date"]): float(row.get("nav") or 0) for row in rows if row.get("source") == source
    }


def _positions_text(bar: Mapping[str, Any] | None) -> str:
    positions = list((bar or {}).get("positions") or [])
    if not positions:
        return "-"
    return ", ".join(
        f"{item.get('asset', '-')} {float(item.get('shares') or 0):g}" for item in positions
    )


def _bar_facts(bar: Mapping[str, Any] | None) -> Any:
    if bar is None:
        return "-"
    digest = str(bar.get("model_hash") or "")
    trades = bar.get("trades") or []
    return Div(
        Span(f"模型 {digest[:12]}" if digest else "无模型记录", title=digest),
        *[
            Div(
                f"{trade.get('tm', '')} {trade.get('asset', '')} "
                f"{ {1: '买入', -1: '卖出'}.get(trade.get('side'), trade.get('side', '')) } "
                f"{trade.get('shares', '')} 股 × {trade.get('price', '')}",
                title=str(trade.get("tid") or ""),
            )
            for trade in trades
        ],
        "" if trades else Div("无成交"),
        cls="whitespace-nowrap text-xs",
    )


def _current_shadow_section(runtime_id: str) -> Any:
    """Show the live shadow account mark alongside closed daily rows."""
    state = tracking_store.get_shadow_state(runtime_id)
    if not state:
        return Span()
    positions = list(state.get("positions") or [])
    rows = [
        Tr(
            Td(str(item.get("asset") or "-")),
            Td(f"{float(item.get('shares') or 0):g}", cls="text-right"),
            Td(f"{float(item.get('mv') or 0):,.2f}", cls="text-right"),
        )
        for item in positions
        if float(item.get("shares") or 0) > 0
    ]
    if not rows:
        rows = [Tr(Td("暂无持仓", colspan=3, cls="text-center text-gray-500"))]
    quote_at = str(state.get("last_quote_at") or "")
    mark = f"行情时间 {quote_at}" if quote_at else "尚未收到实时估值"
    if not quote_at and tracking_store.latest_daily(runtime_id, "dry_run"):
        mark = "按模拟成交价记账，盘后日线校正见净值对照"
    return Div(
        H2("当前影子账户", cls="mt-6 text-base font-semibold text-gray-900"),
        Div(
            Span(f"净值 {float(state.get('nav') or state.get('cash') or 0):,.2f}"),
            Span(f"现金 {float(state.get('cash') or 0):,.2f}"),
            Span(mark),
            cls="flex flex-wrap gap-4 text-xs text-gray-600",
        ),
        Table(
            Thead(Tr(Th("标的"), Th("数量", cls="text-right"), Th("市值", cls="text-right"))),
            Tbody(*rows),
            cls="mt-2 w-full text-sm",
        ),
        id=f"current-shadow-{runtime_id.replace(':', '-')}",
        hx_get=f"/tracking/{runtime_id}/shadow-current",
        hx_trigger="every 5s",
        hx_swap="outerHTML",
        cls="border-t pt-3",
    )


def _intraday_row(slot: str, sources: Mapping[str, Mapping[str, Any]]) -> Any:
    shadow = sources.get("dry_run")
    actual = sources.get("actual")
    diff = float(shadow["nav"]) - float(actual["nav"]) if shadow and actual else None
    return Tr(
        Td(slot.replace("T", " ").replace("+08:00", ""), cls="whitespace-nowrap"),
        Td(f"{float(shadow['nav']):,.2f}" if shadow else "-", cls="text-right"),
        Td(
            f"{float(actual['nav']):,.2f}" if actual else ("实际缺失" if shadow else "-"),
            cls="text-right text-amber-600" if shadow and not actual else "text-right",
        ),
        Td(f"{diff:,.2f}" if diff is not None else "-", cls="text-right"),
        Td(_positions_text(shadow), cls="text-xs"),
        Td(_positions_text(actual), cls="text-xs"),
        Td(_bar_facts(shadow)),
        Td(_bar_facts(actual)),
    )


def _intraday_rows(bars: list[dict[str, Any]]) -> list[Any]:
    by_slot: dict[str, dict[str, dict[str, Any]]] = {}
    for bar in bars:
        by_slot.setdefault(str(bar["bar_slot"]), {})[str(bar["source"])] = bar
    rows = [_intraday_row(slot, by_slot[slot]) for slot in sorted(by_slot)]
    if rows:
        return rows
    return [
        Tr(
            Td(
                "暂无已闭合 30m bar；缺口会在下一交易时段自动回补。",
                colspan=8,
                cls="py-6 text-center text-gray-500",
            )
        )
    ]


def _intraday_section(portfolio_id: str, run: Mapping[str, Any] | None) -> Any:
    """Render closed 30m bars with the persisted gap slots."""
    bars = tracking_store.list_bars(portfolio_id=portfolio_id, bar_interval="30m")
    if not bars and (run or {}).get("bar_interval") != "30m":
        return Span()
    rows = _intraday_rows(bars)
    gaps = list((run or {}).get("gap_slots") or [])
    by_slot: dict[str, set[str]] = {}
    for bar in bars:
        by_slot.setdefault(str(bar["bar_slot"]), set()).add(str(bar["source"]))
    missing_actual = sum(
        1 for sources in by_slot.values() if "dry_run" in sources and "actual" not in sources
    )
    gap_text = f"待回补: {', '.join(gaps[-5:])}" if gaps else "无待回补缺口"
    return Div(
        H2("逐 30m bar", cls="mt-6 text-base font-semibold text-gray-900"),
        Span(
            f"实际缺失 {missing_actual} 个 · " if missing_actual else "",
            f"待回补缺口 {len(gaps)} 个 · {gap_text}" if gaps else gap_text,
            cls="text-xs text-gray-500",
        ),
        Div(
            Table(
                Thead(
                    Tr(
                        Th("bar 槽位"),
                        Th("影子运行净值", cls="text-right"),
                        Th("实际净值", cls="text-right"),
                        Th("差异", cls="text-right"),
                        Th("影子运行持仓"),
                        Th("实际持仓"),
                        Th("影子模型与成交"),
                        Th("实际模型与成交"),
                    ),
                    cls="text-xs text-gray-500 border-b",
                ),
                Tbody(*rows, cls="text-sm"),
                cls="w-full",
            ),
            cls="mt-2 max-h-[360px] overflow-auto",
        ),
    )


def _drawdown(values: list[float]) -> float:
    peak = 0.0
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return worst


def _view_href(portfolio_id: str, view: str, *, demo: bool) -> str:
    query = "" if view == _NAV_VIEW else f"?view={view}"
    if demo:
        query += ("&" if query else "?") + "demo=1"
    return f"/tracking/{portfolio_id}{query}"


def _view_tabs(portfolio_id: str, view: str, *, demo: bool) -> Any:
    def tab(label: str, target: str) -> Any:
        active = view == target
        return A(
            label,
            href=_view_href(portfolio_id, target, demo=demo),
            cls=f"q-btn q-btn--sm {'q-btn--primary' if active else 'q-btn--ghost'}",
            aria_current="page" if active else None,
        )

    return Div(
        tab("净值对照", _NAV_VIEW),
        tab("信号对照", _SIGNAL_VIEW),
        cls="flex gap-2",
        data_tracking_view=view,
    )


def _shadow_signal_section(
    portfolio_id: str,
    run: dict[str, Any] | None,
    *,
    samples: tuple[Any, Any] | None = None,
) -> Any:
    """Show the actual and shadow selections for the same closed slot.

    The slot comes from the durable records, not from a "last success" cursor:
    a slot that is still waiting for data or failed is the current one, so a
    repeated or failed instance is never hidden behind an older success key.
    ``samples`` carries the read-only demo records so the demo never reads or
    writes the real tracking stores.
    """
    from quantide.web.components.signal_panels import SignalPanel

    interval = str((run or {}).get("bar_interval") or "1d")
    if samples is not None:
        actual, shadow = samples
        slot: str | None = str(actual.slot)
    else:
        from quantide.service.strategy_signals import ACTUAL, SHADOW, preferred_slot, store_for

        store = store_for(tracking_store.path)
        slot = preferred_slot(store, portfolio_id, run=run, bar_interval=interval)
        actual, shadow = (
            store.latest_for_portfolio(
                portfolio_id, source=source, slot=slot, bar_interval=interval
            )
            for source in (ACTUAL, SHADOW)
        )
    if not slot:
        heading = "暂无可对照的信号记录"
    elif interval == "30m":
        heading = f"30 分钟 K 线结束时间：{slot.replace('T', ' ')[:16]}"
    else:
        heading = f"交易日：{slot}"
    return Div(
        H2(heading, cls="text-sm font-medium text-gray-700 mb-3"),
        Div(
            SignalPanel(
                title="账户选股信号",
                signal=actual,
                empty_hint="该账户尚未产生选股记录。",
                data_attr="data-trade-signal",
                shared_slot=slot,
            ),
            SignalPanel(
                title="影子运行信号",
                signal=shadow,
                empty_hint="影子运行尚未产生该交易日的信号。",
                data_attr="data-shadow-signal",
                shared_slot=slot,
            ),
            cls="signal-comparison",
        ),
        cls="mt-6 scroll-mt-24",
        id="shadow-signals",
    )


def _tracking_page_body(
    portfolio_id: str,
    *,
    run: dict[str, Any] | None,
    rows: list[dict[str, Any]],
    view: str,
    demo: bool,
    samples: tuple[Any, Any] | None = None,
    latest_model: str = "",
    toggle: Any = None,
) -> Any:
    series = _tracking_series(rows)
    table_rows: list[Any] = []
    _append_tracking_table_rows(series.actual, series.dates, series.shadow, table_rows)
    if not table_rows:
        table_rows.append(
            Tr(
                Td(
                    "暂无跟踪数据；影子运行任务会在收盘后生成。",
                    colspan=4,
                    cls="py-8 text-center text-gray-500",
                )
            )
        )

    summary = Div(
        Div(
            H2("影子运行对照", cls="text-lg font-semibold text-gray-900"),
            Span(
                f"影子模型: {latest_model or '-'}",
                cls="text-xs text-gray-500",
            ),
            cls="flex flex-col gap-1",
        ),
        Div(
            Span(
                f"影子运行回撤 {_tracking_drawdown(series.shadow_values)}%",
                cls="text-xs text-gray-600",
            ),
            Span(
                f"实际回撤 {_tracking_drawdown(series.actual_values)}%",
                cls="text-xs text-gray-600",
            ),
            Span(
                f"最大差异 {max(series.diffs) - min(series.diffs):,.2f}"
                if series.diffs
                else "最大差异 -",
                cls="text-xs text-gray-600",
            ),
            cls="flex flex-wrap gap-4",
        )
        if view == _NAV_VIEW
        else None,
        toggle if toggle is not None else Span(),
        cls="flex flex-wrap items-start justify-between gap-4",
    )

    nav_body: list[Any] = [
        Div(id=f"tracking_chart_{portfolio_id}", cls="mt-4 h-[320px] w-full"),
        Script(src=ECHARTS_SRC),
        _tracking_chart(portfolio_id, series),
        Div(
            Table(
                Thead(
                    Tr(
                        Th("日期"),
                        Th("影子运行净值", cls="text-right"),
                        Th("实际净值", cls="text-right"),
                        Th("差异", cls="text-right"),
                    ),
                    cls="text-xs text-gray-500 border-b",
                ),
                Tbody(*table_rows, cls="text-sm"),
                cls="w-full",
            ),
            cls="mt-4 overflow-x-auto",
        ),
    ]
    if not demo:
        nav_body.append(_current_shadow_section(str((run or {}).get("runtime_id") or "")))
        nav_body.append(_intraday_section(portfolio_id, run))

    selected = (
        _shadow_signal_section(portfolio_id, run, samples=samples) if view == _SIGNAL_VIEW else None
    )

    return Div(
        Div(
            A("← 返回交易", href="/trade", cls="text-sm text-gray-500 hover:text-gray-900"),
            cls="mb-4",
        ),
        Div(
            summary,
            Div(
                _view_tabs(portfolio_id, view, demo=demo),
                cls="mt-4",
            ),
            *([selected] if selected is not None else nav_body),
            cls="card p-3 sm:p-6",
        ),
    )


def _demo_banner(portfolio_id: str, view: str) -> Any:
    return Div(
        Div(
            Span(
                "只读示例",
                cls="rounded bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800",
            ),
            Span(
                "以下为演示数据，不代表真实账户，也不会写入跟踪存储。",
                cls="text-xs text-gray-600",
            ),
            cls="flex flex-wrap items-center gap-2",
        ),
        A("退出示例 →", href=_view_href(portfolio_id, view, demo=False), cls="q-btn q-btn--sm"),
        cls="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg "
        "border border-amber-200 bg-amber-50 px-4 py-3",
        data_tracking_demo="1",
    )


def _render_demo(req: Request, layout: MainLayout, view: str) -> Any:
    from quantide.web.pages.tracking_demo import DEMO_MODEL, demo_daily_rows, demo_signals

    portfolio_id = str(req.path_params["portfolio_id"])
    body = _tracking_page_body(
        portfolio_id,
        run=None,
        rows=demo_daily_rows(),
        view=view,
        demo=True,
        samples=demo_signals(),
        latest_model=DEMO_MODEL,
    )
    content = Div(
        _demo_banner(portfolio_id, view),
        body,
        cls="mx-auto w-full max-w-[1200px] p-6",
    )
    layout.set_main_block(content)
    return render_layout(req, layout)


def _factor_alert(portfolio_id: str) -> Any:
    from quantide.service.session_factors import factor_notice

    notice = factor_notice(tracking_store, portfolio_id)
    return Div(notice, role="alert", cls="text-amber-700") if notice else None


def tracking_page(req: Request) -> Any:
    query = getattr(req, "query_params", {}) or {}
    demo = str(query.get("demo") or "").lower() in {"1", "true", "yes"}
    view = _SIGNAL_VIEW if str(query.get("view") or "") == _SIGNAL_VIEW else _NAV_VIEW

    session = req.scope.get("session", {}) if hasattr(req, "scope") else {}
    layout = MainLayout(title="影子运行对照", user=session.get("auth"))
    layout.set_sidebar_active("/trade")

    if demo:
        layout.header_active = "仿真"
        return _render_demo(req, layout, view)

    portfolio_id = str(req.path_params.get("portfolio_id") or "")
    runs = [run for run in tracking_store.list_runs() if run.get("portfolio_id") == portfolio_id]
    run = runs[0] if runs else None
    mode = str(run.get("runtime_id", "")).split(":", 1)[0] if run else ""
    layout.header_active = "实盘" if mode == "live" else "仿真"
    rows = tracking_store.list_daily(portfolio_id=portfolio_id)
    latest_model = next(
        (row.get("model_hash") for row in reversed(rows) if row.get("model_hash")), ""
    )
    toggle = (
        Form(
            Button(
                "关闭影子运行" if run.get("dry_run_enabled") else "开启影子运行",
                type="submit",
                cls="q-btn q-btn--sm whitespace-nowrap",
            ),
            action=f"/tracking/{portfolio_id}/toggle",
            method="POST",
            cls="inline-flex",
        )
        if run is not None
        else Span("尚未创建跟踪任务", cls="text-xs text-gray-400")
    )

    body = _tracking_page_body(
        portfolio_id,
        run=run,
        rows=rows,
        view=view,
        demo=False,
        latest_model=latest_model,
        toggle=toggle,
    )
    layout.set_main_block(
        Div(_factor_alert(portfolio_id), body, cls="mx-auto w-full max-w-[1200px] p-6")
    )
    return render_layout(req, layout)


async def toggle_tracking(req: Request) -> Any:
    """切换影子运行开关；模型维护任务不受影响。"""
    portfolio_id = str(req.path_params.get("portfolio_id") or "")
    runs = [run for run in tracking_store.list_runs() if run.get("portfolio_id") == portfolio_id]
    if runs:
        run = runs[0]
        tracking_store.update_run(
            run["runtime_id"],
            dry_run_enabled=not bool(run.get("dry_run_enabled")),
        )
    return RedirectResponse(f"/tracking/{portfolio_id}", status_code=303)


@rt("/{portfolio_id}/shadow-current")
async def current_shadow(portfolio_id: str) -> Any:
    """Return the live shadow account fragment for polling clients."""
    runs = [run for run in tracking_store.list_runs() if run.get("portfolio_id") == portfolio_id]
    runtime_id = str(runs[0].get("runtime_id") or "") if runs else ""
    return _current_shadow_section(runtime_id)


__all__ = ["tracking_app", "tracking_page", "toggle_tracking", "rt"]


@dataclass
class _TrackingSeries:
    shadow: dict[str, float]
    actual: dict[str, float]
    dates: list[str]
    shadow_values: list[float | None]
    actual_values: list[float | None]
    diffs: list[float]


def _tracking_series(rows: list[dict[str, Any]]) -> _TrackingSeries:
    """Align actual and shadow equity on the union of their observation dates."""
    shadow = _series(rows, "dry_run")
    actual = _series(rows, "actual")
    dates = sorted(set(shadow) | set(actual))
    shadow_values = [shadow.get(day) for day in dates]
    actual_values = [actual.get(day) for day in dates]
    diffs = [
        (shadow.get(day) or 0) - (actual.get(day) or 0)
        for day in dates
        if day in shadow and day in actual
    ]
    return _TrackingSeries(shadow, actual, dates, shadow_values, actual_values, diffs)


def _tracking_chart(portfolio_id: str, series: _TrackingSeries) -> Any:
    """Render the two aligned account-equity series."""
    chart_id = json.dumps(f"tracking_chart_{portfolio_id}").replace("<", "\\u003c")
    chart_script = Script(
        f"""
        (function() {{
            var el = document.getElementById({chart_id});
            if (!el || typeof echarts === 'undefined') return;
            var chart = echarts.init(el);
            chart.setOption({{
                tooltip: {{ trigger: 'axis' }},
                legend: {{ data: ['影子运行', '实际账户'] }},
                grid: {{ left: 8, right: 20, top: 40, bottom: 8, containLabel: true }},
                xAxis: {{ type: 'category', data: {json.dumps(series.dates)} }},
                yAxis: {{ type: 'value', scale: true }},
                series: [
                    {{ name: '影子运行', type: 'line', showSymbol: false,
                       data: {json.dumps(series.shadow_values)} }},
                    {{ name: '实际账户', type: 'line', showSymbol: false,
                       data: {json.dumps(series.actual_values)} }}
                ]
            }});
            window.addEventListener('resize', function() {{ chart.resize(); }});
        }})();
        """
    )
    return chart_script


def _tracking_drawdown(values: Sequence[float | None]) -> str:
    return f"{_drawdown([value for value in values if value is not None]) * 100:.2f}"
