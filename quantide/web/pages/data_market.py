"""行情数据管理页面"""

import asyncio
import datetime
import re
from collections.abc import Mapping, Sequence
from typing import Any, cast
from urllib.parse import urlencode

from fasthtml.common import A, Button, Div, Form, Input, Label, P
from starlette.requests import Request
from starlette.responses import RedirectResponse

from quantide.config.settings import get_settings
from quantide.core.market_time import market_today
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.sync_task import DataSyncTask
from quantide.service.background import run_blocking, start_background
from quantide.web.application import fast_app
from quantide.web.components import market_integrity as ui
from quantide.web.components.dataset_pages import (
    DatasetPage,
    DatasetProgressDialog,
    DatasetTabs,
    dataset_progress_response,
    new_sync_status,
)
from quantide.web.pages import minute_integrity
from quantide.web.theme import AppTheme

# 定义子路由应用
data_market_app, rt = fast_app(hdrs=AppTheme.headers())
rt("/minute30", methods=["GET"])(minute_integrity.minute_page)
rt("/minute30/check", methods=["GET"])(minute_integrity.minute_check)

# ========== 全局同步状态 ==========
_sync_status = new_sync_status(stage="")
_TABS = ui.TABS


def _get_active_tab(req: Request) -> str:
    return req.query_params.get("tab", "overview")


def _TabNav(active_tab: str) -> Any:
    return DatasetTabs(
        "/data/market",
        active_tab,
        _TABS,
    )


def _OverviewTab() -> Any:
    """概要 Tab 内容"""
    try:
        last = calendar.last_trade_date()
        end = daily_bars.end
        return ui.overview(
            "日线",
            daily_bars,
            _coverage_card(),
            "/data/market/?tab=verify",
            "/system/market/",
            stale=bool(end and last and end < last),
        )
    except Exception as exc:
        return Div(P(f"获取行情信息失败: {exc}", cls="text-red-500"))


def _coverage_card() -> Any:
    """Show market-level gaps from the configured epoch to the latest bar."""
    from quantide.service.data_coverage import build_coverage_report
    from quantide.service.data_gaps import DataGapStore

    epoch = get_settings().epoch
    end = daily_bars.end
    if not isinstance(end, datetime.date):
        return Div(
            P("数据完整性：日线数据尚未初始化。", cls="text-sm text-amber-700"),
            cls="mt-6 p-4 bg-amber-50 rounded-lg border border-amber-200",
        )
    try:
        report = build_coverage_report(epoch, end, required=("daily_bars",), epoch=epoch)
        blocked = DataGapStore().blocking("daily_bars", epoch, end)
        unfillable = [
            r for r in blocked if any(r.overlaps(g.start, g.end) for g in report.blocking_gaps)
        ]
    except Exception as exc:
        return Div(
            P(f"数据完整性检查失败：{exc}", cls="text-sm text-red-600"),
            cls="mt-6 p-4 bg-red-50 rounded-lg border border-red-200",
        )
    gaps = sorted(report.blocking_gaps, key=lambda gap: gap.end, reverse=True)
    if not gaps and not unfillable:
        return Div(
            P(f"数据完整性：从 {epoch} 到 {end} 的日线交易日连续。", cls="text-sm text-green-700"),
            cls="mt-6 p-4 bg-green-50 rounded-lg border border-green-200",
        )
    missing_days = sum(gap.count for gap in gaps)
    ranges = [
        P(
            f"{gap.start} ~ {gap.end}（{gap.count} 个交易日）",
            A(
                "前往补全",
                href=f"/data/market/?tab=update&start_date={gap.start}&end_date={gap.end}",
                cls="text-sm text-amber-800 underline ml-2",
            ),
            cls="text-sm text-gray-700",
        )
        for gap in gaps[:5]
    ]
    unfillable_text = (
        P(
            f"其中有 {len(unfillable)} 条日线记录无法自动补全，详见风险事件中心。",
            cls="text-sm text-red-600",
        )
        if unfillable
        else None
    )
    return Div(
        P(
            f"数据完整性：从 {epoch} 到 {end} 缺少 {len(gaps)} 段、共 {missing_days} 个交易日。",
            cls="text-sm font-medium text-amber-800",
        ),
        *ranges,
        unfillable_text,
        Div(
            A("查看告警", href="/system/risk-events/", cls="text-sm text-amber-800 underline"),
            cls="mt-2",
        ),
        cls="mt-6 p-4 bg-amber-50 rounded-lg border border-amber-200",
    )


def _VerifyTab(req: Request) -> Any:
    today = market_today()
    query = req.query_params
    return ui.verification(
        _valid_iso_date(query.get("start_date")) or str(today.replace(month=1, day=1)),
        _valid_iso_date(query.get("end_date")) or str(today),
        query.get("assets", ""),
        "按证券检查交易日缺失、价格异常和重复记录。缺失可能涉及停牌。",
        method="post",
        action="/data/market/do-verify",
        hx_post="/data/market/do-verify",
    )


def _valid_iso_date(raw: object) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _UpdateTab(req: Request | None = None) -> Any:
    """手动补全 Tab 内容"""
    from quantide.service.data_coverage import default_backtest_date_window

    default_start, _, _ = default_backtest_date_window("1d")
    today_str = str(market_today())
    query = req.query_params if req is not None else {}
    start_value = _valid_iso_date(query.get("start_date")) or default_start
    end_value = _valid_iso_date(query.get("end_date")) or today_str
    form = Form(
        Label(
            "指数代码",
            Input(
                name="index_codes",
                value="000300.SH,000905.SH,000852.SH,932000.CSI",
                cls="q-input",
                placeholder="逗号分隔",
            ),
            title="可留空，多个代码用逗号分隔",
        ),
        *ui.date_fields(start_value, end_value),
        Button("立即更新", type="submit", cls="q-btn q-btn--primary", id="update-btn"),
        method="post",
        action="/data/market/do-update",
        hx_post="/data/market/do-update",
        hx_target="#update-dialog-container",
        hx_disabled_elt="#update-btn",
        cls="integrity-fields",
    )
    return Div(
        ui.panel(
            "手动补全行情数据",
            form,
            P(
                "按月补全交易日历、证券列表、日线、市值、指数日线与历史成分，支持断点续传。",
                cls="text-sm text-gray-500",
            ),
        ),
        Div(id="update-dialog-container"),
    )


def _BrowseTab(req: Request) -> RedirectResponse:
    """Keep old bookmarks without maintaining a second quote browser."""
    keys = {"asset": "code", "start": "start_date", "end": "end_date"}
    params = {new: req.query_params[key] for key, new in keys.items() if req.query_params.get(key)}
    query = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(f"/system/market/{query}", status_code=303)


@rt("/")
async def index(req: Request) -> Any:
    active_tab = _get_active_tab(req)

    if active_tab == "verify":
        content = _VerifyTab(req)
    elif active_tab == "update":
        content = _UpdateTab(req)
    elif active_tab == "browse":
        return _BrowseTab(req)
    else:
        content = _OverviewTab()

    return DatasetPage(
        req,
        "/data/market",
        "日线完整性",
        "bar-chart",
        active_tab,
        _TABS,
        content,
    )


@rt("/do-verify", methods="post")
async def verify_submission(req: Request) -> Any:
    return await do_verify(await req.form())


async def do_verify(form: Mapping[str, object]) -> Any:
    from quantide.service.data_verification import verify_daily_history

    try:
        if "start_date" in form or "end_date" in form:
            start = datetime.date.fromisoformat(str(form.get("start_date")))
            end = datetime.date.fromisoformat(str(form.get("end_date")))
        else:  # Legacy clients submit whole years.
            start = datetime.date(int(cast(str | int, form.get("start_year", 2024))), 1, 1)
            end = datetime.date(int(cast(str | int, form.get("end_year", 2024))), 12, 31)
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        codes = re.split(r"[,，\s]+", str(form.get("assets") or "").upper())
        assets = list(dict.fromkeys(code for code in codes if code))
        result = await run_blocking(verify_daily_history, start, end, assets)
        return Div(
            P(f"已校验 {result['assets']} 个标的", cls="font-semibold"),
            ui.metrics(
                [
                    ("缺失交易日", f"{result['missing']:,}"),
                    ("非法价格/重复行", f"{result['invalid']:,}"),
                ]
            ),
            P("；".join(result["examples"])) if result["examples"] else None,
            P("缺失可能涉及停牌，需核对数据源；本次未推定停牌。") if result["missing"] else None,
            P("所选范围未发现缺口或异常。")
            if not result["missing"] and not result["invalid"]
            else None,
            cls="space-y-3",
        )
    except Exception as exc:
        return P(f"校验未完成：{exc}", role="alert")


# ========== SSE 更新逻辑 (复用 init_wizard 模式) ==========


async def _run_market_sync(
    start_date: datetime.date,
    end_date: datetime.date,
    index_codes: Sequence[str] | None = None,
) -> Any:
    global _sync_status
    _sync_status["is_running"] = True
    _sync_status["completed"] = False
    _sync_status["error"] = None
    _sync_status["progress"] = 0
    _sync_status["message"] = "准备同步..."

    try:
        from quantide.service.data_sync import SyncParams, data_sync_service
        from quantide.service.sync_jobs import wait_for_sync

        task = data_sync_service.create_task(
            SyncParams(
                start_date=start_date,
                end_date=end_date,
                index_codes=list(index_codes or []),
                include_minute=False,
            )
        )
        _sync_status["task_id"] = task.task_id
        await wait_for_sync(task.task_id, _market_task_progress, data_sync_service)
        _sync_status.update(progress=100, message="同步完成", completed=True)
    except asyncio.CancelledError:
        _sync_status["error"] = "服务停止，数据任务被中断"
        raise
    except Exception as exc:
        _sync_status["error"] = str(exc)
    finally:
        _sync_status["is_running"] = False


def _market_task_progress(task: DataSyncTask | None) -> None:
    if task is not None:
        _sync_status.update(progress=min(99, task.progress), message=task.message)


@rt("/do-update", methods="post")
async def do_update(req: Request) -> Any:
    form = await req.form()
    start_date_str = form.get("start_date")
    end_date_str = form.get("end_date")

    try:
        if not isinstance(start_date_str, str) or not isinstance(end_date_str, str):
            raise ValueError("Invalid date")
        s_dt = datetime.datetime.strptime(start_date_str, "%Y-%m-%d").date()
        e_dt = datetime.datetime.strptime(end_date_str, "%Y-%m-%d").date()
    except Exception:
        return Div("日期格式不正确", cls="text-red-500")

    index_codes = [
        code.strip() for code in str(form.get("index_codes") or "").split(",") if code.strip()
    ]
    if s_dt > e_dt:
        return Div("开始日期不能晚于结束日期", cls="text-red-500")
    if _sync_status["is_running"]:
        return Div("已有日线补全任务正在运行，请在数据同步页查看进度后再试。", cls="text-amber-700")
    _sync_status.update(new_sync_status(), is_running=True, message="准备同步...")
    start_background(_run_market_sync(s_dt, e_dt, index_codes))

    # 返回进度对话框 (简化版)
    return DatasetProgressDialog(
        "market", "数据更新进度", "/data/market/sync-progress", close_id="close-btn"
    )


@rt("/sync-progress")
async def sync_progress() -> Any:
    return dataset_progress_response(_sync_status)
