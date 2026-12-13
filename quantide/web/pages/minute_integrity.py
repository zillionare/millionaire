"""Local 30-minute data diagnostics under system maintenance."""

import datetime as dt
from typing import Any
from urllib.parse import urlencode

from fasthtml.common import (
    A,
    Div,
    Label,
    Option,
    P,
    Select,
    Span,
    Table,
    Tbody,
    Td,
    Th,
    Thead,
    Tr,
)
from loguru import logger
from starlette.requests import Request

from quantide.core.market_time import market_today
from quantide.data import get_minute_bars_store
from quantide.service.background import run_blocking
from quantide.service.init_wizard import init_wizard
from quantide.service.minute30_plan import minute30_request
from quantide.service.minute_backfill import MINUTE_HISTORY_READY_TIME
from quantide.service.minute_integrity import MinuteIntegrity, MinuteIssue, check_minute_integrity
from quantide.web.components import market_integrity as ui
from quantide.web.components.dataset_pages import DatasetPage

PATH = "/data/market/minute30"
_SCOPES = {"example_pool": "示例标的池", "all_shsz": "全部沪深股票"}


def _issue_row(issue: MinuteIssue) -> Any:
    query = urlencode(
        dict(interval="30m", code=issue.asset, start_date=issue.day, end_date=issue.day)
    )
    return Tr(
        Td(issue.asset),
        Td(str(issue.day)),
        Td(issue.reason),
        Td(A("查看行情", href=f"/system/market/?{query}", cls="q-btn q-btn--sm q-btn--ghost")),
    )


def _result(report: MinuteIntegrity) -> Any:
    counts = (
        ("完整", report.complete),
        ("已确认停牌", report.suspended),
        ("全天缺失", report.absent),
        ("时段不全或异常", report.abnormal),
    )
    return Div(
        P(f"已校验 {report.assets} 个标的 · {report.first} 至 {report.last}", cls="font-semibold"),
        P("按证券和交易日统计，一只证券的一个交易日计一次。", cls="text-xs text-gray-500"),
        ui.metrics([(label, f"{value:,}") for label, value in counts]),
        _issues(report) if report.examples else P("所选范围未发现缺口或异常。"),
        cls="space-y-3",
    )


def _issues(report: MinuteIntegrity) -> Any:
    return Div(
        P(
            f"最近 {len(report.examples)} 条异常（共 {report.absent + report.abnormal:,} 条），"
            "可缩小日期或指定证券复查。",
            cls="text-sm text-gray-600",
        ),
        Table(
            Thead(Tr(*(Th(s) for s in ("证券", "交易日", "诊断", "查询")))),
            Tbody(*(_issue_row(x) for x in report.examples)),
            cls="uk-table uk-table-divider uk-table-small text-sm",
        ),
        cls="overflow-x-auto",
    )


def _overview() -> Any:
    try:
        store = get_minute_bars_store()
    except RuntimeError:
        store = None
    mode = _SCOPES.get(init_wizard.get_state().minute30_mode, "未开启")
    notes = [f"自动同步：{mode}。"]
    if store is None or not store.total_dates:
        notes.append("暂无历史分钟线，请先补全数据。")
    else:
        notes.append("数据天数按本地已有行情统计。请在数据校验中检查每只证券的 8 个收盘时刻。")
    return ui.overview(
        "30 分钟线",
        store,
        P(*notes, cls="text-sm text-gray-600"),
        f"{PATH}?tab=verify",
        "/system/market/?interval=30m",
    )


def _filters(req: Request) -> Any:
    state = init_wizard.get_state()
    mode = state.minute30_mode
    scope = mode if mode in _SCOPES else "example_pool"
    window = minute30_request(
        scope, end=market_today(), epoch=state.epoch, history_start=state.history_start_date
    )
    query = req.query_params
    codes = query.get("assets", "")
    cutoff = MINUTE_HISTORY_READY_TIME.strftime("%H:%M")
    return Div(
        ui.verification(
            query.get("start_date") or str(window.start),
            query.get("end_date") or str(window.end),
            codes,
            f"每个交易日校验 8 个收盘时刻，最多校验一年。{cutoff} 前不检查当天数据。"
            "排除上市前、退市后和已确认的停牌日。",
            scope=Label(
                "校验范围",
                Select(
                    *(Option(v, value=k, selected=k == scope) for k, v in _SCOPES.items()),
                    name="scope",
                    cls="q-input",
                ),
            ),
            hx_get=f"{PATH}/check",
            hx_trigger="load, submit" if mode in _SCOPES or codes else "submit",
        ),
        A("前往数据同步", href="/system/jobs/#minute30-sync", cls="q-btn q-btn--sm"),
        Span(
            "手动同步覆盖全部沪深股票最近一年，不按校验条件下载。", cls="text-sm text-gray-500 ml-3"
        ),
    )


def _update() -> Any:
    return ui.panel(
        "手动补全行情数据",
        P("在数据同步中找到「沪深 30 分钟线」，点击「立即同步」。"),
        P(
            "补全全部沪深股票最近一年的可用分钟线，不按校验条件下载，也不改变自动同步范围。"
            "北交所分钟线不在 BaoStock 覆盖内。",
            cls="text-sm text-gray-500",
        ),
        A("前往数据同步", href="/system/jobs/#minute30-sync", cls="q-btn"),
    )


def minute_page(req: Request) -> Any:
    """Preserve direct checks from backtests and quote browsing, otherwise show overview."""
    q = req.query_params
    selected = any(q.get(key) for key in ("assets", "start_date", "end_date"))
    tab = q.get("tab", "verify" if selected else "overview")
    if tab == "verify":
        content = _filters(req)
    elif tab == "update":
        content = _update()
    else:
        tab, content = "overview", _overview()
    return DatasetPage(req, PATH, "30 分钟线完整性", "bar-chart", tab, ui.TABS, content, leaf=True)


async def minute_check(req: Request) -> Any:
    """Run only a local scan, off the event loop."""
    q = req.query_params
    try:
        start = dt.date.fromisoformat(q.get("start_date", ""))
        end = dt.date.fromisoformat(q.get("end_date", ""))
    except ValueError:
        return P("请填写有效的开始和结束日期。", role="alert")
    try:
        report = await run_blocking(
            check_minute_integrity, start, end, q.get("scope", ""), q.get("assets", "")
        )
    except (ValueError, RuntimeError) as exc:
        return P(f"校验未完成：{exc}", role="alert")
    except Exception:
        logger.exception("本地 30 分钟线校验失败")
        return P("校验未完成，请检查本地行情文件和交易日历。", role="alert")
    return _result(report)
