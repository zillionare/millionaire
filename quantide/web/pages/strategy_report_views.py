"""Strategy report views."""

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

import fasthtml.common as fh
from fasthtml.common import *
from fasthtml.common import (
    H3,
    A,
    Div,
    Input,
    P,
    Script,
    Span,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
    to_xml,
)
from monsterui.all import *
from monsterui.all import TableT
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from quantide.service.factor_audit import (
    backtest_audit_binding,
    backtest_factor_ids,
    backtest_wind_tunnel_badge,
    bind_backtest_audit_records,
    latest_report_payload,
    report_markdown,
    strict_attribution_binding,
)
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.components.pagination import PaginationBar, paginate_groups
from quantide.web.layouts.main import MainLayout
from quantide.web.pages.qualification_ui import verification_progress
from quantide.web.pages.strategy_format import (
    _format_number,
    _format_percent,
    _metric_value_class,
    _strategy_modal_script,
)
from quantide.web.pages.strategy_log_views import (
    _build_log_panel,
    _build_log_rows,
)
from quantide.web.pages.strategy_metrics import (
    _build_daily_positions,
    _build_date_axis,
    _build_metrics_payload,
    _build_series_payload,
    _resolve_backtest_status,
)
from quantide.web.pages.strategy_routes import (
    BACKTEST_REPORT_TABS,
    POSITION_DAYS_PAGE_SIZE,
    TRADE_SORT_BUY_TIME,
    TRADE_SORT_DIRECTIONS,
    TRADE_SORT_RETURN,
    rt,
)
from quantide.web.pages.strategy_trade_report import (
    _build_trade_pair_rows,
    _build_trade_pair_table,
    _paginate_trade_pairs,
    _sort_trade_pair_rows,
)
from quantide.web.pages.wind_tunnel_ui import wind_tunnel_card
from quantide.web.session_data import SessionData
from quantide.web.template_assets import render_asset
from quantide.web.theme import ECHARTS_SRC


def _trade_table(portfolio_id: str, query_params: Mapping[str, str], page: int) -> Any:
    trade_sort = str(query_params.get("sort") or "").strip()
    if trade_sort not in {TRADE_SORT_BUY_TIME, TRADE_SORT_RETURN}:
        trade_sort = ""
    trade_direction = str(query_params.get("dir") or "asc").strip()
    if trade_direction not in TRADE_SORT_DIRECTIONS:
        trade_direction = "asc"
    trade_pair_rows = _build_trade_pair_rows(portfolio_id)
    trade_pair_rows = _sort_trade_pair_rows(trade_pair_rows, trade_sort, trade_direction)
    trade_pair_rows, trade_page, trade_total_pages, trade_total = _paginate_trade_pairs(
        trade_pair_rows, page
    )
    return _build_trade_pair_table(
        portfolio_id,
        trade_pair_rows,
        trade_page,
        trade_total_pages,
        trade_total,
        sort=trade_sort,
        direction=trade_direction,
    )


def _build_positions_table(portfolio_id: str, page: int) -> Any:
    """Render one page of daily positions without splitting a trading day."""
    pages, current, total_pages, total_days = paginate_position_days(
        _build_daily_positions(portfolio_id), page
    )
    position_trs = []
    last_date = None
    for row in pages:
        dt = row.get("dt")
        if dt != last_date:
            position_trs.append(
                Tr(
                    Td(dt, colspan="6", cls="bg-gray-50 font-semibold"),
                    data_position_date=str(dt),
                )
            )
            last_date = dt
        position_trs.append(
            Tr(
                Td(row.get("asset", "")),
                Td(f"{row.get('shares', 0):.2f}"),
                Td(f"{row.get('avail', 0):.2f}"),
                Td(f"{row.get('price', 0):.2f}"),
                Td(f"{row.get('mv', 0):.2f}"),
                Td(f"{row.get('profit', 0):.2f}"),
            )
        )
    table = Table(
        Thead(Tr(Th("标的"), Th("持仓"), Th("可用"), Th("价格"), Th("市值"), Th("浮盈"))),
        Tbody(*position_trs, id="positions_body"),
        cls=TableT.striped + " text-xs",
    )
    pagination = PaginationBar(
        page=current,
        total_pages=total_pages,
        summary=f"第 {current}/{total_pages} 页 · 共 {total_days} 个交易日",
        url=lambda target: _position_page_url(portfolio_id, target),
        jump_action=f"/strategy/backtest/{portfolio_id}",
        hidden_fields=[("tab", "positions")],
        aria_label="每日持仓分页",
    )
    return Div(table, pagination)


def paginate_position_days(
    rows: list[dict[str, Any]], page: int, page_size: int = POSITION_DAYS_PAGE_SIZE
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Paginate daily positions by trading day, keeping each day intact."""
    return paginate_groups(rows, page, group_key="dt", page_size=page_size)


def _position_page_url(portfolio_id: str, page: int) -> str:
    return f"/strategy/backtest/{portfolio_id}?{urlencode({'tab': 'positions', 'page': page})}"


def _report_overview_extras(portfolio_id: str) -> Any:
    """Compose the overview-only evidence cards (strict attribution, gate, factors)."""
    cards = [
        _report_strict_attribution(portfolio_id),
        _report_strategy_gate(portfolio_id),
        _report_factor_evidence(portfolio_id),
    ]
    present = [card for card in cards if card is not None]
    return Div(*present) if present else None


def _render_backtest_report(
    query_params: Mapping[str, str],
    portfolio_id: str,
    active_tab: str,
    layout: MainLayout,
    page: int,
) -> Any:
    """Build only the active tab, so paging one table never loads the others."""
    layout.sidebar_menu = _build_backtest_sidebar_menu(portfolio_id, active_tab)

    status, backtest_error = _resolve_backtest_status(portfolio_id)
    if active_tab == "trades":
        table = _trade_table(portfolio_id, query_params, page)
        active_panel = _report_data_panel("交易详情", active_tab, table)
    elif active_tab == "positions":
        table = _build_positions_table(portfolio_id, page)
        active_panel = _report_data_panel("每日持仓", active_tab, table)
    elif active_tab == "logs":
        active_panel = _build_log_panel(
            portfolio_id=portfolio_id, status=status, rows=_build_log_rows(portfolio_id, limit=200)
        )
    else:
        active_panel = _report_overview(portfolio_id)
    extras = _report_overview_extras(portfolio_id) if active_tab == "overview" else None
    back_link = _report_back_link(portfolio_id)
    layout.set_main_block(
        lambda: Div(
            Script(src=ECHARTS_SRC),
            Div(
                Div(
                    back_link,
                    _report_error_panel(backtest_error),
                    _build_cheat_on_close_badge(portfolio_id),
                    _build_consistency_warning_badge(portfolio_id),
                    active_panel,
                    extras,
                    cls="max-w-6xl mx-auto py-8",
                )
            ),
            _strategy_modal_script(),
            Div(id="modal-container"),
        )
    )


def _report_back_link(portfolio_id: str) -> Any:
    """返回报告页的“返回策略详情”链接，标签使用用户可见策略名。"""
    strategy_name, strategy_display_name = _report_strategy_identity(portfolio_id)
    return A(
        f"← 返回策略详情（{strategy_display_name}）" if strategy_display_name else "← 返回策略详情",
        href=f"/strategy/{strategy_name}" if strategy_name else "/strategy",
        cls="text-gray-500 hover:text-gray-800 mb-4 inline-block",
    )


def _report_strategy_identity(portfolio_id: str) -> tuple[str, str]:
    """返回回测记录的策略机器名与用户可见名称。

    报告页只用于展示；链接和存储仍使用机器名，未知策略回退到机器名。
    """
    from quantide.data.sqlite import db
    from quantide.web.pages.strategy_format import _resolve_strategy_display_name

    portfolio = db.get_portfolio(portfolio_id)
    name = str(getattr(portfolio, "name", "") or "")
    return name, _resolve_strategy_display_name(name) if name else ""


def _gate_job_status_line(job: Any, error: str) -> Any:
    if error:
        return P(
            f"重检失败：{error}",
            id="strategy_gate_job_status",
            cls="text-xs text-red-600 mt-2",
        )
    if job is None:
        return None
    if job.status == "failed":
        return P(
            f"策略验证失败：{job.error or job.message}",
            id="strategy_gate_job_status",
            cls="text-xs text-red-600 mt-2",
        )
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service.strategy_wind_tunnel import badge_label

    message = job.message
    tone = "text-blue-600"
    if job.status == "completed" and job.result_status:
        result = Status(job.result_status)
        tone = "text-green-700" if result is Status.PASS else "text-amber-700"
        message = f"策略验证：{badge_label(result)}"
    return P(
        message,
        id="strategy_gate_job_status",
        cls=f"text-xs {tone} mt-2",
    )


_PENDING_BACKTEST_STATUSES = frozenset({"running", "pending", "stopping"})


def _current_gate_job(portfolio_id: str) -> Any:
    from quantide.service.strategy_gate_jobs import get_backtest_gate_job

    try:
        return get_backtest_gate_job(portfolio_id)
    except Exception:
        return None


def _strategy_gate_verdict(portfolio_id: str) -> tuple[Any | None, Any, str]:
    import datetime as dt

    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service.factor_presets import resolve_strategy
    from quantide.service.strategy_gate import deploy_gate_verdict

    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    if run is None:
        return None, Status.UNVERIFIED, "未找到回测记录"
    run_status = str(getattr(run, "status", "finished") or "finished")
    if run_status in _PENDING_BACKTEST_STATUSES:
        return run, Status.UNVERIFIED, "回测完成后再检查是否可以转入仿真。"
    if run_status != "finished":
        err = str(getattr(run, "error", "") or "").strip()
        detail = f"：{err}" if err else ""
        return run, Status.UNVERIFIED, f"本次回测未完成{detail}。请重新运行回测。"
    verdict = deploy_gate_verdict(
        resolve_strategy(run.strategy_name),
        config=run.config,
        preset_id=run.preset_id or None,
        start=dt.date.fromisoformat(str(run.start_date)),
        end=dt.date.fromisoformat(str(run.end_date)),
        initial_cash=getattr(run, "initial_cash", None),
    )
    return run, verdict.badge, verdict.reason


def _gate_card_attrs(portfolio_id: str, polling: bool) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "cls": "mt-6 rounded-lg border border-gray-200 bg-white p-4",
        "id": "strategy_gate",
    }
    if polling:
        attrs.update(
            hx_get=f"/strategy/backtest/{portfolio_id}/gate/status",
            hx_trigger="every 1s",
            hx_target="#strategy_gate",
            hx_swap="outerHTML",
        )
    return attrs


def _job_gate_state(portfolio_id: str, job: Any) -> tuple[Any | None, Any, str] | None:
    """Resolve badge/reason from an active or terminal gate job without rescanning."""
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service.strategy_gate_jobs import ACTIVE_JOB_STATUSES

    if job is None:
        return None
    status = str(getattr(job, "status", "") or "")
    if status in ACTIVE_JOB_STATUSES:
        run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        return run, Status.UNVERIFIED, str(getattr(job, "message", "") or "策略验证进行中")
    if status == "completed":
        result = str(getattr(job, "result_status", "") or "")
        if result:
            run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
            return run, Status(result), str(getattr(job, "message", "") or f"重检完成：{result}")
    if status == "failed":
        run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        err = str(getattr(job, "error", "") or getattr(job, "message", "") or "重检失败")
        return run, Status.UNVERIFIED, err
    return None


def _resolve_gate_display(
    portfolio_id: str, job: Any, *, use_job_cache: bool, error: str
) -> tuple[Any | None, Any, str] | None:
    from quantide.data.datasets.wind_tunnel import Status
    from quantide.service.strategy_gate_jobs import ACTIVE_JOB_STATUSES

    try:
        use_job = job is not None and (use_job_cache or job.status in ACTIVE_JOB_STATUSES)
        resolved = _job_gate_state(portfolio_id, job) if use_job else None
        run, badge, reason = (
            resolved if resolved is not None else _strategy_gate_verdict(portfolio_id)
        )
        if run is None and not error:
            return None
        return run, badge, reason
    except Exception as exc:
        return None, Status.UNVERIFIED, f"无法核对策略验证结果：{type(exc).__name__}: {exc}"


def _simulation_headline(status: str, cached: bool, polling: bool, passed: bool) -> str:
    if status == "failed":
        return "回测失败，暂不能转入仿真"
    if status in _PENDING_BACKTEST_STATUSES:
        return "回测进行中"
    if cached:
        return "正在进行策略验证" if polling else "请刷新报告查看仿真条件"
    return "可以转入仿真" if passed else "暂不能转入仿真"


def _simulation_badge(status: str, badge: Any, cached: bool, polling: bool) -> Any:
    from quantide.data.datasets.wind_tunnel import Status

    passed = badge is Status.PASS and status == "finished" and not polling
    tone = "text-green-700" if passed and not cached else "text-amber-700"
    return P(
        _simulation_headline(status, cached, polling, passed),
        id="strategy_gate_badge",
        data_status=badge.value,
        cls=f"text-base font-bold {tone} mb-1",
    )


def _report_strategy_gate(
    portfolio_id: str, *, error: str = "", use_job_cache: bool = False
) -> Any:
    """Strategy wind-tunnel gate state for this backtest; informational, never blocking."""
    from quantide.service.strategy_gate_jobs import ACTIVE_JOB_STATUSES

    job = _current_gate_job(portfolio_id)
    display = _resolve_gate_display(portfolio_id, job, use_job_cache=use_job_cache, error=error)
    if display is None:
        return None
    run, badge, reason = display
    run_status = str(getattr(run, "status", "finished") or "finished")
    polling = (job is not None and job.status in ACTIVE_JOB_STATUSES) or (
        run is not None and run_status in _PENDING_BACKTEST_STATUSES
    )
    cached_job = job is not None and (use_job_cache or job.status in ACTIVE_JOB_STATUSES)
    items = [
        H3("策略验证与仿真", cls="text-sm font-semibold mb-2"),
        _simulation_badge(run_status, badge, cached_job, polling),
        P(reason, cls="text-xs text-gray-600") if reason and not cached_job else None,
        _report_strategy_qualification(portfolio_id),
        _gate_job_status_line(job, error),
        _verification_link(run, badge) if run is not None and not polling else None,
    ]
    return Div(
        *[item for item in items if item is not None],
        **_gate_card_attrs(portfolio_id, polling),
    )


def _verification_link(run: Any, badge: Any) -> Any:
    from quantide.data.datasets.wind_tunnel import Status

    # A run with custom factors can need validation even when the default is certified.
    name = run.strategy_name
    needed = (
        badge in {Status.STALE, Status.FAIL, Status.UNVERIFIED}
        and getattr(run, "status", "finished") == "finished"
    )
    query = "?" + urlencode({"verify": name}) if needed else ""
    return A(
        "返回策略列表查看策略验证",
        href=f"/strategy/{query}#qualification-{name}",
        cls="inline-block mt-3 text-sm underline",
    )


def _report_strategy_qualification(portfolio_id: str) -> Any:
    """Show the implementation qualification next to (never instead of) the gate."""
    from quantide.service.factor_presets import resolve_strategy
    from quantide.service.strategy_qualification import qualification_for
    from quantide.web.pages.qualification_ui import qualification_badge

    try:
        run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        if run is None:
            return None
        strategy_class = resolve_strategy(run.strategy_name)
        verdict = qualification_for(strategy_class, config=dict(run.config or {}))
    except Exception as exc:
        return P("无法读取策略验证结果。", title=str(exc), cls="text-sm text-amber-700")
    return Div(
        Span("策略代码：", cls="text-sm text-gray-600"),
        qualification_badge(verdict, target_id=portfolio_id),
        P("策略验证检查策略代码有没有错误，不保证盈利。", cls="text-xs text-gray-500 mt-1"),
        id="strategy_qualification",
        cls="mt-2",
    )


def _report_factor_evidence(portfolio_id: str) -> Any:
    """Show bound external-factor evidence, not a strategy verdict."""
    if not backtest_factor_ids(portfolio_id):
        return None
    return wind_tunnel_card(
        backtest_wind_tunnel_badge(portfolio_id),
        run_url=f"/strategy/backtest/{portfolio_id}/audit/run",
        export_url=f"/strategy/backtest/{portfolio_id}/audit/export",
        title="外部因子风洞证据",
    )


def _report_strict_attribution(portfolio_id: str) -> Any:
    """Read-only view of a completed strict CLI ablation's verified attribution.

    The association is written only by ``run_strict_ablation`` onto the run's
    existing audit binding and is keyed by the experiment id.  A run without a
    trusted, structurally complete association renders nothing, so a missing,
    wrong-id or cross-profile record can never surface numbers here.
    """
    from quantide.web.pages.studio_cards import attribution_section

    association = strict_attribution_binding(portfolio_id)
    if association is None:
        return None
    section = attribution_section(association.get("attribution"))
    if section is None:
        return None
    runs = association.get("runs") or {}
    role = "基线" if str(association.get("role") or "") == "baseline" else "变体"
    peers = " · ".join(
        f"{'基线' if label == 'baseline' else '变体'} "
        f"{str((runs.get(label) or {}).get('portfolio_id') or '')}"
        for label in ("baseline", "variant")
    )
    return Div(
        H3("严格源周期消融归因", cls="text-sm font-semibold mb-2"),
        P(
            f"实验：{association.get('experiment_id')} · 本记录为{role} · {peers}",
            cls="text-xs text-gray-600 mb-1",
        ),
        section,
        cls="mt-4 rounded-lg border border-gray-200 bg-gray-50 p-3",
        id="strict-attribution",
    )


def _normalize_backtest_tab(value: object) -> str:
    """规范化回测报告标签。"""
    key = str(value or "overview").strip().lower()
    if key not in BACKTEST_REPORT_TABS:
        return "overview"
    return key


def _build_backtest_sidebar_menu(
    portfolio_id: str,
    active_tab: str,
) -> list[dict[str, Any]]:
    """构建回测报告侧边栏。"""
    children = []
    for tab, title in BACKTEST_REPORT_TABS.items():
        children.append(
            {
                "title": title,
                "url": f"/strategy/backtest/{portfolio_id}?tab={tab}",
                "active": tab == active_tab,
            }
        )

    return [
        {
            "title": "策略列表",
            "url": "/strategy",
            ("icon_path"): (
                "M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 "
                "5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2"
            ),
        },
        {
            "title": "回测报告",
            "url": f"/strategy/backtest/{portfolio_id}",
            ("icon_path"): (
                "M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 "
                "0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 "
                "2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z"
            ),
            "active": True,
            "children": children,
        },
    ]


def _build_cheat_on_close_badge(portfolio_id: str) -> Any:
    """回测报告 header 区 amber badge (#49)。

    当 cheat_on_close=True 时显示 amber badge + 实际决策时刻（收盘前 n 分钟，
    D-47），提示用户此回测基于 forming bar 撮合，与实盘有偏差。决策时刻取自
    持久化的解析结果，不写死 "14:57"。

    进程重启后 _backtest_history 为空, 必须回退到 _resolve_backtest_run 从持久化
    specs 恢复 cheat metadata, 否则历史报告永远走 hidden 分支.
    """
    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    if run is None or not getattr(run, "cheat_on_close", False):
        return Div(id="cheat_badge", cls="hidden")
    cheat_tm = getattr(run, "cheat_on_close_time", "") or "?"
    lead = int(getattr(run, "cheat_on_close_lead_minutes", 0) or 0)
    moment = f"收盘前 {lead} 分钟 @ {cheat_tm}" if lead else f"@ {cheat_tm}"
    return Div(
        Span(
            "⚠ ",
            Span("cheat_on_close"),
            Span(f" {moment}", cls="font-mono"),
            cls=(
                "inline-flex items-center px-3 py-1 rounded-full "
                "text-xs font-semibold bg-gray-100 text-gray-700 "
                "border border-gray-300"
            ),
        ),
        Span(
            " 撮合价基于 forming bar (实盘有 < 1 tick 偏差)",
            cls="ml-2 text-xs text-gray-500",
        ),
        cls="mb-4 flex items-center",
        id="cheat_badge",
    )


def _consistency_badge_for_interval(interval: str) -> Any:
    """Render non-blocking yellow D-42 warning badge for 30m runs when report warns."""
    from quantide.core.intervals import normalize_interval
    from quantide.data.datasets.consistency import load_consistency_report

    if normalize_interval(interval or "1d") != "30m":
        return Div(id="minute_daily_consistency_badge", cls="hidden")
    report = load_consistency_report()
    if not isinstance(report, dict) or str(report.get("status") or "") != "WARN":
        return Div(id="minute_daily_consistency_badge", cls="hidden")
    summary = str(report.get("rule_summary") or "检测到 30m 与日线一致性差异")
    return Div(
        Span(
            f"⚠ 30m 与日线一致性 WARN · {summary}",
            cls=(
                "inline-flex items-center px-3 py-1 rounded-full text-xs font-semibold "
                "bg-amber-100 text-amber-800 border border-amber-300"
            ),
        ),
        Span(
            " 仅提醒，不阻断回测与仿真",
            cls="ml-2 text-xs text-amber-700",
        ),
        cls="mb-4 flex items-center",
        id="minute_daily_consistency_badge",
    )


def _build_consistency_warning_badge(portfolio_id: str) -> Any:
    """Build non-blocking D-42 warning badge for a 30m backtest report."""
    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    interval = str(getattr(run, "interval", "1d") or "1d") if run is not None else "1d"
    return _consistency_badge_for_interval(interval)


def _build_strategy_consistency_badge(strategy_cls: Any) -> Any:
    """Build non-blocking D-42 warning badge for a 30m strategy detail page."""
    interval = str(getattr(strategy_cls, "BAR_INTERVAL", "1d") or "1d")
    return _consistency_badge_for_interval(interval)


def _require_gate_operator(req: Request) -> JSONResponse | None:
    """Verify an active authenticated session when auth is enabled."""
    from quantide.web.auth.manager import AuthManager

    user = req.scope.get("user")
    if user is None:
        if AuthManager.get_instance() is not None:
            return JSONResponse({"error": "请先登录"}, status_code=401)
        return None
    if not getattr(user, "active", True):
        return JSONResponse({"error": "账户已停用"}, status_code=403)
    role = str(getattr(user, "role", "user") or "user")
    if role not in {"user", "manager", "admin"}:
        return JSONResponse({"error": "无权执行策略验证"}, status_code=403)
    return None


@rt("/backtest/{portfolio_id}/gate/check", methods=["POST"])
async def run_backtest_gate_check(req: Request, portfolio_id: str) -> Any:
    """Trigger an isolated single-flight local re-check for this backtest."""
    from quantide.service.background import run_blocking
    from quantide.service.strategy_gate import TunnelToolError
    from quantide.service.strategy_gate_jobs import start_backtest_gate_check

    denied = _require_gate_operator(req)
    if denied is not None:
        return denied
    in_list = req.query_params.get("view") == "list" and req.headers.get("HX-Request")
    try:
        job, _ = start_backtest_gate_check(portfolio_id)
    except TunnelToolError as exc:
        code = 404 if exc.code == "backtest_not_found" else 409
        message = str(exc)
        if in_list:
            return P(f"无法开始验证：{message}", role="alert", cls="text-sm text-red-700")
        if req.headers.get("HX-Request"):
            # R-18: signing the whole market is blocking work; keep it off the loop.
            rendered = await run_blocking(
                lambda: _report_strategy_gate(portfolio_id, error=message)
            )
            return HTMLResponse(to_xml(rendered), status_code=code)
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=code)
    if in_list:
        return await run_blocking(verification_progress, portfolio_id, job)
    if req.headers.get("HX-Request"):
        return await run_blocking(_report_strategy_gate, portfolio_id)
    return RedirectResponse(f"/strategy/backtest/{portfolio_id}", status_code=303)


@rt("/backtest/{portfolio_id}/gate/status")
def backtest_gate_status(req: Request, portfolio_id: str) -> Any:
    """Return the current gate re-check job state (HTML partial or JSON)."""
    from quantide.service.strategy_gate_jobs import get_backtest_gate_job

    denied = _require_gate_operator(req)
    if denied is not None:
        return denied
    if req.query_params.get("view") == "list":
        return verification_progress(portfolio_id, get_backtest_gate_job(portfolio_id))
    if req.query_params.get("format") == "json":
        return _gate_status_json(portfolio_id, get_backtest_gate_job(portfolio_id))
    return _report_strategy_gate(portfolio_id, use_job_cache=True)


def _gate_status_json(portfolio_id: str, job: Any) -> JSONResponse:
    try:
        cached = _job_gate_state(portfolio_id, job)
        if cached is not None:
            run, badge, reason = cached
        else:
            run, badge, reason = _strategy_gate_verdict(portfolio_id)
    except Exception as exc:
        return JSONResponse(
            {
                "portfolio_id": portfolio_id,
                "job": job.as_dict() if job is not None else None,
                "badge": "UNVERIFIED",
                "paper_eligible": False,
                "reason": f"无法核对策略验证结果：{type(exc).__name__}: {exc}",
            }
        )
    if run is None:
        return JSONResponse({"error": f"回测记录不存在：{portfolio_id}"}, status_code=404)
    return JSONResponse(
        {
            "portfolio_id": portfolio_id,
            "backtest_status": str(getattr(run, "status", "finished") or "finished"),
            "job": job.as_dict() if job is not None else None,
            "badge": badge.value,
            "paper_eligible": badge.value == "PASS",
            "reason": reason,
        }
    )


@rt("/backtest/{portfolio_id}/audit/run", methods=["post"])
def run_backtest_wind_tunnel(req: Request, portfolio_id: str) -> RedirectResponse:
    from quantide.service.research_cli import check_factor

    for factor_id in backtest_factor_ids(portfolio_id):
        try:
            check_factor(factor_id)
        except (KeyError, ValueError, FileNotFoundError, RuntimeError):
            continue
    bind_backtest_audit_records(portfolio_id)
    return RedirectResponse(f"/strategy/backtest/{portfolio_id}", status_code=303)


def _bound_report_payloads(
    binding: dict[str, Any] | None, factor_ids: list[str]
) -> list[dict[str, Any]]:
    versions = (binding or {}).get("factor_versions") or {}
    audit_run_ids = (binding or {}).get("audit_run_ids") or {}
    payloads = []
    for factor_id in factor_ids:
        run_id = str(audit_run_ids.get(factor_id) or "")
        if not run_id:
            continue
        payload = latest_report_payload({"run_id": run_id}, factor_id=factor_id)
        bound = str(versions.get(factor_id) or "")
        if payload is not None and (not bound or str(payload.get("source_hash") or "") == bound):
            payloads.append(payload)
    return payloads


@rt("/backtest/{portfolio_id}/audit/export")
def export_backtest_wind_tunnel(req: Request, portfolio_id: str) -> Response:
    binding = backtest_audit_binding(portfolio_id)
    factor_ids = backtest_factor_ids(portfolio_id)
    if binding is None and factor_ids:
        return Response(
            "回测缺少不可变审计身份，不能导出最新报告冒充历史证据",
            status_code=404,
            media_type="text/plain; charset=utf-8",
        )
    payloads = _bound_report_payloads(binding, factor_ids)
    if not payloads:
        return Response("尚无风洞报告", status_code=404, media_type="text/plain; charset=utf-8")
    view = backtest_wind_tunnel_badge(portfolio_id)
    if req.query_params.get("format") == "md":
        sections = [
            "# 策略回测风洞证据",
            f"- portfolio_id: `{portfolio_id}`",
            f"- badge: **{view.badge_status}**",
            "",
        ]
        sections.extend(report_markdown(payload) for payload in payloads)
        return Response(
            "\n".join(sections),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="wind-tunnel-{portfolio_id}.md"'
            },
        )
    import json

    return Response(
        json.dumps(
            {"portfolio_id": portfolio_id, "badge": view.badge_status, "reports": payloads},
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="wind-tunnel-{portfolio_id}.json"'},
    )


@rt("/backtest/{portfolio_id}")
def backtest_result(req: Request, session: SessionData, portfolio_id: str) -> Any:
    _, strategy_display_name = _report_strategy_identity(portfolio_id)
    title = f"回测报告 - {strategy_display_name}" if strategy_display_name else "回测报告"
    layout = MainLayout(title=title, user=session.get("auth"))
    layout.header_active = "策略"
    query_params = getattr(req, "query_params", {}) or {}
    active_tab = _normalize_backtest_tab(query_params.get("tab"))
    page_param = _page_param(query_params.get("page"))
    _render_backtest_report(query_params, portfolio_id, active_tab, layout, page_param)

    return layout.render(req)


def _page_param(value: object) -> int:
    """Parse one page query value, falling back to the first page."""
    try:
        return int(str(value or 1))
    except (TypeError, ValueError):
        return 1


REPORT_METRICS = [
    ("annual_return", "年化收益", "percent"),
    ("total_returns", "累计收益", "percent"),
    ("max_drawdown", "最大回撤", "percent"),
    ("volatility", "波动率", "percent"),
    ("sharpe", "夏普比率", "number"),
    ("sortino", "索提诺比率", "number"),
    ("calmar", "卡玛比率", "number"),
    ("alpha", "Alpha", "percent"),
    ("beta", "Beta", "number"),
    ("win_rate", "胜率", "percent"),
    ("profit_factor", "盈亏比", "number"),
    ("payoff_ratio", "收益风险比", "number"),
    ("avg_return", "平均收益", "percent"),
    ("avg_win", "平均盈利", "percent"),
    ("avg_loss", "平均亏损", "percent"),
    ("best_day", "最佳单日", "percent"),
    ("worst_day", "最差单日", "percent"),
    ("tail_ratio", "尾部比", "number"),
    ("skew", "偏度", "number"),
    ("kurtosis", "峰度", "number"),
    ("value_at_risk", "VaR", "percent"),
    ("information_ratio", "信息比率", "number"),
]


def _report_metrics(metrics_payload: Mapping[str, Any]) -> Any:
    """Render the named metrics with one formatting rule."""
    metrics_entries = []
    for key, label, fmt in REPORT_METRICS:
        value = metrics_payload.get(key)
        value_text = _format_percent(value) if fmt == "percent" else _format_number(value)
        value_cls = _metric_value_class(value)
        metrics_entries.append(
            Div(
                Span(f"{label}:", cls="text-gray-500"),
                Span(value_text, id=f"metric_{key}", cls=f"{value_cls} ml-1"),
                cls="text-sm",
            )
        )
    metrics_text = Div(*metrics_entries, cls="flex flex-wrap gap-x-6 gap-y-2")
    return metrics_text


def _report_dates(portfolio_id: str, axis: list[str]) -> tuple[str, str]:
    """Show the requested window before the first equity snapshot is written."""
    from quantide.web.pages.data_market import _valid_iso_date

    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    start = _valid_iso_date(getattr(run, "start_date", None))
    end = _valid_iso_date(getattr(run, "end_date", None))
    return start or (axis[0] if axis else ""), end or (axis[-1] if axis else "")


def _report_overview(portfolio_id: str) -> Any:
    """Compose the metrics, date filters and equity chart for one report."""
    date_axis = _build_date_axis(portfolio_id)
    series_payload = _build_series_payload(portfolio_id, date_axis)
    metrics_text = _report_metrics(_build_metrics_payload(portfolio_id))
    filter_start_value, filter_end_value = _report_dates(portfolio_id, date_axis)
    chart_id = f"chart_{portfolio_id}"
    benchmark_code = str(series_payload.get("benchmark_code") or "")
    benchmark_label = str(series_payload.get("benchmark_label") or "")
    benchmark_notice = str(series_payload.get("benchmark_notice") or "")
    benchmark_series_name = f"基准（{benchmark_label}）" if benchmark_label else ""
    chart_script = Script(
        render_asset(
            "backtest-chart.js.tmpl",
            chart_id=chart_id,
            date_axis_json=json.dumps(series_payload["date_axis"]),
            total_series_json=json.dumps(series_payload["total"]),
            benchmark_series_json=json.dumps(series_payload["benchmark"]),
            benchmark_name_json=json.dumps(benchmark_series_name),
            daily_pnl_json=json.dumps(series_payload["daily_pnl"]),
            trade_count_json=json.dumps(series_payload["trade_count"]),
            portfolio_id=portfolio_id,
            metric_format_json=json.dumps({key: fmt for key, _, fmt in REPORT_METRICS}),
        )
    )
    benchmark_banner = P(
        f"比较基准：{benchmark_label}" if benchmark_code else "比较基准：不设基准",
        cls="text-xs text-gray-500 mb-2",
    )
    notice_node = (
        P(benchmark_notice, cls="text-xs text-amber-700 mb-2") if benchmark_notice else None
    )
    overview_panel = Div(
        Div(
            H3("收益概述", cls="text-xl font-bold mb-2"),
            benchmark_banner,
            notice_node,
            metrics_text,
            cls="mb-4",
            id="overview",
        ),
        Div(
            H3("收益曲线", cls="text-xl font-bold mb-4"),
            Div(
                Div(
                    fh.Label("开始日期", cls="block text-xs text-gray-500 mb-1"),
                    Input(
                        id="filter_start",
                        type="date",
                        value=filter_start_value,
                        cls="input input-sm",
                    ),
                    cls="flex flex-col",
                ),
                Div(
                    fh.Label("结束日期", cls="block text-xs text-gray-500 mb-1"),
                    Input(
                        id="filter_end",
                        type="date",
                        value=filter_end_value,
                        cls="input input-sm",
                    ),
                    cls="flex flex-col",
                ),
                cls="flex flex-wrap gap-4 mb-4",
            ),
            Div(
                id=chart_id,
                cls="w-full h-[560px] bg-white p-4 rounded-xl shadow-sm border border-gray-100",
            ),
            chart_script,
            cls="mt-6",
        ),
    )
    return overview_panel


def _report_error_panel(backtest_error: str | None) -> Any:
    return (
        Div(
            H3("运行错误", cls="text-sm font-semibold text-red-700 mb-2"),
            P(backtest_error, id="backtest_error", cls="text-sm text-red-600 whitespace-pre-wrap"),
            cls="mb-4 rounded-lg border border-red-200 bg-red-50 p-4",
        )
        if backtest_error
        else Div(id="backtest_error", cls="hidden")
    )


def _report_data_panel(title: str, panel_id: str, table: Any) -> Any:
    return Div(
        H3(title, cls="text-xl font-bold mb-4"),
        table,
        cls="bg-white p-6 rounded-lg shadow-sm border border-gray-100 mt-6",
        id=panel_id,
    )
