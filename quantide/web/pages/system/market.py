"""系统维护 - 行情数据模块"""

from __future__ import annotations

import asyncio
import datetime
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

import polars as pl
from fasthtml.common import *
from fasthtml.common import (
    A,
    Div,
    Form,
    Span,
    Tr,
)
from fasthtml.common import (
    Button as ActionButton,
)
from fasthtml.common import (
    Input as TextInput,
)
from loguru import logger
from monsterui.all import *
from monsterui.all import (
    H2,
    Td,
    UkIcon,
)
from starlette.requests import Request

from quantide.core.market_time import market_now, market_today
from quantide.data import get_minute_bars_store
from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.stocks import stock_list
from quantide.web.application import fast_app
from quantide.web.components.data_tables import (
    DatasetPagination,
    DatasetTable,
    pagination_button_class,
)
from quantide.web.layouts.main import MainLayout
from quantide.web.theme import PRIMARY_COLOR, AppTheme

# 定义子路由应用
system_market_app, rt = fast_app(hdrs=AppTheme.headers())

_FILTER_CONTROL_STYLE = (
    "height:36px;width:144px;min-height:36px;margin:0;box-sizing:border-box;padding:0 12px;"
)


def _parse_flag(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class _MarketView:
    code: str = ""
    start_date: str = ""
    end_date: str = ""
    adjust: str = "none"
    page: int = 1
    per_page: int = 20
    show_turnover: bool = False
    show_limits: bool = False
    show_st: bool = False
    interval: str = "1d"

    @property
    def intraday(self) -> bool:
        return self.interval == "30m"

    @classmethod
    def from_request(cls, req: Request) -> _MarketView:
        query = req.query_params
        intraday = query.get("interval") == "30m"
        page = query.get("page", "1")
        size = query.get("per_page", "20")
        return cls(
            interval="30m" if intraday else "1d",
            code=query.get("code", "").strip().upper(),
            start_date=query.get("start_date", ""),
            end_date=query.get("end_date", ""),
            adjust="qfq" if not intraday and query.get("adjust") == "qfq" else "none",
            page=max(1, int(page)) if page.isdecimal() and len(page) <= 8 else 1,
            per_page=int(size) if size in {"20", "50", "100"} else 20,
            show_turnover=_parse_flag(query.get("show_turnover", "")),
            show_limits=not intraday and _parse_flag(query.get("show_limits", "")),
            show_st=not intraday and _parse_flag(query.get("show_st", "")),
        )

    @property
    def show_identity(self) -> bool:
        return not self.code.strip()

    def url(self, *, page: int | None = None, per_page: int | None = None) -> str:
        params = {
            "code": self.code,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "adjust": self.adjust,
            "page": str(self.page if page is None else page),
            "per_page": str(self.per_page if per_page is None else per_page),
        }
        if self.intraday:
            params["interval"] = self.interval
        for name in ("show_turnover", "show_limits", "show_st"):
            if getattr(self, name):
                params[name] = "1"
        return f"/system/market/?{urlencode(params)}"


def _state_button_class(active: bool) -> str:
    selected = (
        "bg-white text-[#e41815] border-[#e41815] font-semibold" if active else "border-black/20"
    )
    return f"q-btn q-btn--sm whitespace-nowrap {selected}"


def _display_asset(asset: str) -> str:
    """Drop the exchange suffix in compact market tables."""
    return asset.partition(".")[0]


def _adjust_toggle(state: _MarketView) -> A:
    active = state.adjust == "qfq"
    target = replace(state, adjust="none" if active else "qfq", page=1)
    return A(
        "前复权" if active else "不复权",
        href=target.url(),
        title="切换复权",
        aria_label="切换复权",
        cls=_state_button_class(active),
    )


def _toggle_button(state: _MarketView, show_label: str, hide_label: str, key: str) -> A:
    active = bool(getattr(state, key))
    if key == "show_turnover":
        target = replace(state, show_turnover=not active, page=1)
    elif key == "show_limits":
        target = replace(state, show_limits=not active, page=1)
    elif key == "show_st":
        target = replace(state, show_st=not active, page=1)
    else:
        raise ValueError(f"unknown market toggle: {key}")
    return A(
        hide_label if active else show_label,
        href=target.url(),
        cls=_state_button_class(active),
    )


def _hidden_inputs(state: _MarketView) -> list[Any]:
    inputs: list[Any] = [
        TextInput(type="hidden", name="adjust", value=state.adjust),
        TextInput(type="hidden", name="per_page", value=str(state.per_page)),
    ]
    if state.intraday:
        inputs.append(TextInput(type="hidden", name="interval", value="30m"))
    for name in ("show_turnover", "show_limits", "show_st"):
        if getattr(state, name):
            inputs.append(TextInput(type="hidden", name=name, value="1"))
    return inputs


def _interval_tabs(state: _MarketView) -> Div:
    return Div(
        *(
            A(
                label,
                href=replace(state, interval=interval, page=1).url(),
                cls=_state_button_class(state.interval == interval),
                aria_current="page" if state.interval == interval else None,
            )
            for interval, label in (("1d", "日线"), ("30m", "30 分钟线"))
        ),
        Span(
            "本地未复权行情 · 时间为每根 K 线的收盘时刻" if state.intraday else "本地历史日线",
            cls="text-xs text-gray-500",
        ),
        cls="mb-4 flex flex-wrap items-center gap-2",
    )


def _filter_row(state: _MarketView) -> Div:
    return Div(
        Form(
            *_hidden_inputs(state),
            TextInput(
                type="text",
                name="code",
                value=state.code,
                placeholder="证券代码",
                aria_label="证券代码",
                cls="q-input h-9 w-40",
                style=_FILTER_CONTROL_STYLE,
            ),
            TextInput(
                type="date",
                name="start_date",
                value=state.start_date,
                aria_label="起始日期",
                title="起始日期",
                cls="q-input h-9 w-40",
                style=_FILTER_CONTROL_STYLE,
            ),
            TextInput(
                type="date",
                name="end_date",
                value=state.end_date,
                aria_label="结束日期",
                title="结束日期",
                cls="q-input h-9 w-40",
                style=_FILTER_CONTROL_STYLE,
            ),
            ActionButton(
                "查询",
                type="submit",
                cls="q-btn h-9 min-w-[72px] whitespace-nowrap",
                style=(
                    "height:36px;width:72px;min-width:72px;flex:none;margin:0;"
                    "box-sizing:border-box;padding:0 12px;"
                ),
            ),
            method="get",
            cls="flex flex-wrap items-center gap-2",
        ),
        Div(
            None if state.intraday else _adjust_toggle(state),
            _toggle_button(state, "显示成交", "隐藏成交", "show_turnover"),
            None
            if state.intraday
            else _toggle_button(state, "显示涨跌停", "隐藏涨跌停", "show_limits"),
            None if state.intraday else _toggle_button(state, "显示ST", "隐藏ST", "show_st"),
            cls="ml-auto flex flex-wrap items-center justify-end gap-2",
        ),
        cls="mb-4 flex flex-wrap items-center gap-2",
    )


def _asset_code(code: str) -> str:
    """Accept an exact six-digit stock code or an exchange-qualified identifier."""
    if len(code) == 6 and code.isascii() and code.isdecimal():
        matches = [asset for asset in _load_asset_names() if _display_asset(asset) == code]
        if len(matches) == 1:
            return matches[0]
    return code


class _InvalidRange(ValueError):
    """An invalid history filter that can be explained to the user."""


def _date_range(state: _MarketView, latest: datetime.date) -> tuple[datetime.date, datetime.date]:
    try:
        end = datetime.date.fromisoformat(state.end_date) if state.end_date else latest
        if state.start_date:
            start = datetime.date.fromisoformat(state.start_date)
            if not state.code and not state.end_date:
                end = start
        else:
            start = end - datetime.timedelta(days=30) if state.code else end
    except (ValueError, OverflowError) as exc:
        raise _InvalidRange("请填写有效的日期。") from exc
    if start > end:
        raise _InvalidRange("起始日期不能晚于结束日期。")
    if not state.code and start != end:
        raise _InvalidRange("查询多个交易日时，请填写证券代码；不填代码时可查询单日全市场。")
    return start, end


def _minute_data(state: _MarketView) -> tuple[list[dict[str, Any]], int]:
    """Read only stored 30-minute bars, never initiating a download or a live query."""
    store = get_minute_bars_store()
    if store.end is None:
        return [], 0
    now = market_now()
    start, end = _date_range(state, min(store.end, now.date()))
    assets = [_asset_code(state.code)] if state.code else None
    frame = store.get(assets=assets, start=start, end=end, eager_mode=True)
    if not isinstance(frame, pl.DataFrame) or frame.is_empty():
        return [], 0
    return _page_rows(frame.filter(pl.col("date") <= now), state)


def _daily_data(state: _MarketView) -> tuple[list[dict[str, Any]], int]:
    adjustment = state.adjust if state.adjust == "qfq" else None
    if not state.code and not state.start_date and not state.end_date:
        frame = daily_bars.get_bars(
            1, end=market_now(), assets=None, adjust=adjustment, eager_mode=True
        )
    else:
        start, end = _date_range(state, market_today())
        frame = daily_bars.get_bars_in_range(
            start=start,
            end=end,
            assets=[_asset_code(state.code)] if state.code else None,
            adjust=adjustment,
            eager_mode=True,
        )
    if frame is None or frame.is_empty():
        return [], 0
    return _page_rows(frame, state)


def _page_rows(frame: pl.DataFrame, state: _MarketView) -> tuple[list[dict[str, Any]], int]:
    ordered = frame.sort(["date", "asset"], descending=[True, False])
    offset = (state.page - 1) * state.per_page
    return ordered.slice(offset, state.per_page).to_dicts(), ordered.height


def _query_market(state: _MarketView) -> tuple[list[dict[str, Any]], int, str]:
    try:
        data, total = _minute_data(state) if state.intraday else _daily_data(state)
    except _InvalidRange as exc:
        return [], 0, str(exc)
    except Exception as exc:
        logger.warning("读取本地历史行情失败：{}", exc)
        return [], 0, "暂时无法读取本地行情，请在运行时监控中检查数据状态。"
    return data, total, ""


def _get_market_data(
    code: str = "",
    start_date: str = "",
    end_date: str = "",
    adjust: str = "none",
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[dict[str, Any]], int]:
    """Return daily rows for callers of the original query interface."""
    state = _MarketView(code, start_date, end_date, adjust, page, per_page)
    data, total, _ = _query_market(state)
    return data, total


def _load_asset_names() -> dict[str, str]:
    """加载证券代码到名称的映射。"""
    try:
        data = stock_list.data
        if data is None or len(data) == 0:
            return {}
        if "asset" not in data.columns or "name" not in data.columns:
            return {}
        return dict(zip(data["asset"].to_list(), data["name"].to_list(), strict=True))
    except Exception as e:
        logger.debug(f"加载证券名称失败: {e}")
        return {}


def _change_cell(row: Mapping[str, Any], intraday: bool) -> Any:
    base = row.get("open") if intraday else row.get("pre_close", row.get("open"))
    close = row.get("close")
    if not base or not close:
        return Td("-", cls="px-4 py-2 text-sm text-gray-500")
    change = (close - base) / base * 100
    tone = "text-red-500" if change > 0 else ("text-green-500" if change < 0 else "text-gray-500")
    return Td(Span(f"{change:+.2f}%", cls=tone), cls="px-4 py-2 text-sm")


def _market_row(
    row: Mapping[str, Any],
    asset_names: Mapping[str, str],
    state: _MarketView,
) -> Any:
    """Render one row with its display values and optional columns."""
    timestamp = str(row.get("date") or "-").replace("T", " ")
    trade_date = timestamp[:16] if state.intraday else timestamp[:10]
    is_st = "是" if row.get("is_st") else "否"

    cells = []
    if state.show_identity:
        asset = str(row.get("asset") or "-")
        cells.extend(
            [
                Td(_display_asset(asset), cls="px-4 py-2 text-sm font-medium text-gray-900"),
                Td(asset_names.get(asset, "-"), cls="px-4 py-2 text-sm text-gray-900"),
            ]
        )
    cells.extend(
        [
            Td(trade_date, cls="px-4 py-2 text-sm text-gray-900"),
            Td(_market_number(row, "open", ".2f"), cls="px-4 py-2 text-sm text-gray-900"),
            Td(_market_number(row, "high", ".2f"), cls="px-4 py-2 text-sm text-gray-900"),
            Td(_market_number(row, "low", ".2f"), cls="px-4 py-2 text-sm text-gray-900"),
            Td(_market_number(row, "close", ".2f"), cls="px-4 py-2 text-sm text-gray-900"),
            _change_cell(row, state.intraday),
        ]
    )
    if state.show_turnover:
        cells.extend(
            [
                Td(_market_number(row, "volume", ",.0f"), cls="px-4 py-2 text-sm text-gray-500"),
                Td(_market_number(row, "amount", ",.2f"), cls="px-4 py-2 text-sm text-gray-500"),
            ]
        )
    if state.show_limits:
        cells.extend(
            [
                Td(_market_number(row, "up_limit", ".2f"), cls="px-4 py-2 text-sm text-gray-500"),
                Td(_market_number(row, "down_limit", ".2f"), cls="px-4 py-2 text-sm text-gray-500"),
            ]
        )
    if not state.intraday:
        cells.append(
            Td(_market_number(row, "adjust", ".4f"), cls="px-4 py-2 text-sm text-gray-500")
        )
    if state.show_st:
        cells.append(Td(is_st, cls="px-4 py-2 text-sm text-gray-500"))
    return Tr(*cells, cls="hover:bg-gray-50")


def _build_market_table(data: list[dict[str, Any]], total: int, state: _MarketView) -> Any:
    """构建行情数据表格"""
    asset_names = _load_asset_names() if state.show_identity else {}
    headers = (["证券代码", "证券名称"] if state.show_identity else []) + [
        "收盘时间" if state.intraday else "日期",
        "开盘",
        "最高",
        "最低",
        "收盘",
        "本段涨跌幅" if state.intraday else "涨跌",
    ]
    if state.show_turnover:
        headers.extend(["成交量", "成交额"])
    if state.show_limits:
        headers.extend(["涨停价", "跌停价"])
    if not state.intraday:
        headers.append("复权因子")
    if state.show_st:
        headers.append("ST")

    rows: list[Any] = []
    if data:
        rows.extend(_market_row(row, asset_names, state) for row in data)
    else:
        rows.append(
            Tr(
                Td(
                    "暂无数据",
                    colspan=str(len(headers)),
                    cls="px-4 py-8 text-center text-gray-500",
                )
            )
        )

    total_pages = max(1, (total + state.per_page - 1) // state.per_page) if total > 0 else 1
    pagination_info = (
        f"显示第 {(state.page - 1) * state.per_page + 1} 到 "
        f"{min(state.page * state.per_page, total)} 条，共 {total} 条"
        if total > 0
        else "暂无数据"
    )

    return Div(
        DatasetTable(headers, rows),
        DatasetPagination(
            pagination_info,
            state.page,
            state.per_page,
            total_pages,
            lambda number, size: state.url(page=number, per_page=size),
            pagination_button_class,
        ),
        cls="bg-white rounded-lg shadow overflow-hidden",
    )


def _market_result(data: list[dict[str, Any]], total: int, state: _MarketView, error: str) -> Any:
    if error:
        return Div(
            Div(error, role="alert", cls="mb-4 card p-4 text-sm text-amber-800"),
            _build_market_table([], 0, state),
        )
    if not data and total:
        return A("该页已无记录，返回第一页", href=state.url(page=1), cls="q-btn")
    if state.intraday and not data:
        return Div(
            Span("本地暂无符合条件的已收盘 30 分钟线。请检查证券和日期，或到数据同步页补齐。"),
            A("前往数据同步", href="/system/jobs/#minute30-sync", cls="q-btn q-btn--sm"),
            cls="card p-6 flex flex-wrap items-center gap-3 text-sm text-gray-600",
        )
    return _build_market_table(data, total, state)


def _integrity_link(state: _MarketView) -> Any:
    if not state.intraday:
        return A("日线完整性与补全", href="/data/market/", cls="q-btn q-btn--sm")
    params = {
        "assets": _asset_code(state.code) if state.code else "",
        "start_date": state.start_date,
        "end_date": state.end_date,
    }
    query = urlencode({k: v for k, v in params.items() if v})
    href = "/data/market/minute30" + (f"?{query}" if query else "")
    return A("30 分钟线完整性", href=href, cls="q-btn q-btn--sm")


@rt("/")
async def index(req: Request) -> Any:
    """行情数据页面"""
    state = _MarketView.from_request(req)
    logger.info(
        f"market_page called with code='{state.code}', "
        f"start_date='{state.start_date}', end_date='{state.end_date}'"
    )

    data, total, error = await asyncio.to_thread(_query_market, state)

    layout = MainLayout(title="行情数据")
    layout.set_sidebar_active("/system/market")

    page_content = Div(
        Div(
            Div(
                UkIcon("bar-chart-2", size=32, cls="mr-3", style=f"color: {PRIMARY_COLOR};"),
                H2("行情数据", cls="text-2xl font-bold"),
                cls="flex items-center",
            ),
            _integrity_link(state),
            cls="mb-6 flex items-center justify-between gap-3",
        ),
        _interval_tabs(state),
        _filter_row(state),
        Div(_market_result(data, total, state, error), id="market-content"),
        cls="space-y-4",
    )

    layout.set_main_block(page_content)
    return layout.render(req)


@rt("/sync", methods="post")
async def sync_market(req: Request) -> Any:
    """同步行情数据"""
    try:
        await asyncio.to_thread(daily_bars.store.update)
        logger.info("行情数据同步完成")
        try:
            from quantide.service.data_readiness import data_readiness_monitor

            if datetime.datetime.now().time() >= datetime.time(18, 30):
                data_readiness_monitor.check_end_of_day()
            else:
                data_readiness_monitor.check_morning()
        except Exception:
            pass

        state = replace(_MarketView.from_request(req), page=1, per_page=20)
        data, total, error = await asyncio.to_thread(_query_market, state)
        return _market_result(data, total, state, error)
    except Exception as e:
        logger.error(f"同步行情数据失败: {e}")
        return Div(
            UkIcon("alert-circle", cls="text-red-500 mr-2"),
            f"同步失败: {str(e)}",
            cls="flex items-center p-4 bg-red-50 text-red-700 rounded-lg",
        )


def _market_number(row: Mapping[str, Any], key: str, spec: str) -> str:
    value = row.get(key)
    return format(value, spec) if value is not None else "-"
