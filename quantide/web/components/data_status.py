"""Shared data-coverage overview for maintenance pages."""

from __future__ import annotations

from typing import Any

from fasthtml.common import H3, Div, Span, Table, Tbody, Td, Th, Tr


def _build_status_badge(status: str) -> Span:
    if status == "ok":
        return Span("已加载", cls="text-green-600 font-medium")
    if status == "empty":
        return Span("空数据", cls="text-gray-500 font-medium")
    if status == "error":
        return Span("错误", cls="text-red-600 font-medium")
    return Span("未知", cls="text-gray-500 font-medium")


def data_status() -> dict[str, Any]:
    """Return coverage for daily bars, the stock list and the trading calendar."""
    status: dict[str, Any] = {
        "daily_bars": {"status": "unknown", "message": "未初始化", "count": 0},
        "stock_list": {"status": "unknown", "message": "未初始化", "count": 0},
        "calendar": {"status": "unknown", "message": "未初始化", "count": 0},
    }

    try:
        from quantide.data.models.daily_bars import daily_bars

        if daily_bars.total_dates > 0:
            status["daily_bars"] = {
                "status": "ok",
                "message": f"{daily_bars.start} 至 {daily_bars.end}",
                "count": daily_bars.size,
            }
        else:
            status["daily_bars"] = {"status": "empty", "message": "数据为空", "count": 0}
    except Exception as exc:
        status["daily_bars"] = {"status": "error", "message": str(exc), "count": 0}

    try:
        from quantide.data.models.stocks import stock_list

        if stock_list._data is not None and stock_list.size:
            total = stock_list.size
            status["stock_list"] = {
                "status": "ok",
                "message": f"共 {total} 只证券",
                "count": total,
            }
        else:
            status["stock_list"] = {"status": "empty", "message": "数据为空", "count": 0}
    except Exception as exc:
        status["stock_list"] = {"status": "error", "message": str(exc), "count": 0}

    try:
        from quantide.data.models.calendar import calendar

        if calendar._data is not None and len(calendar._data):
            total = len(calendar._data)
            last_date = calendar.last_trade_date()
            status["calendar"] = {
                "status": "ok",
                "message": f"覆盖至 {last_date}" if last_date else "已加载",
                "count": total,
            }
        else:
            status["calendar"] = {"status": "empty", "message": "数据为空", "count": 0}
    except Exception as exc:
        status["calendar"] = {"status": "error", "message": str(exc), "count": 0}

    return status


def build_data_status_card(status: dict[str, Any]) -> Div:
    """Render the coverage overview card shared by maintenance pages."""
    items = [
        ("日线数据", "daily_bars", "📊"),
        ("股票列表", "stock_list", "📋"),
        ("交易日历", "calendar", "📅"),
    ]
    rows = []
    for name, key, icon in items:
        item = status.get(key, {"status": "unknown", "message": "", "count": 0})
        rows.append(
            Tr(
                Th(
                    Span(icon, cls="text-xl mr-2", aria_hidden="true"),
                    name,
                    scope="row",
                    cls="py-3 font-medium text-left whitespace-nowrap",
                ),
                Td(_build_status_badge(item["status"]), cls="px-4 py-3 whitespace-nowrap"),
                Td(item["message"], cls="py-3 text-sm text-gray-500 break-words text-right"),
                cls="border-b border-gray-100 last:border-0",
            )
        )
    return Div(
        Div(
            H3("数据状态", cls="text-lg font-semibold text-gray-900 mb-3"),
            cls="border-b pb-2 mb-4",
        ),
        Div(
            Table(
                Tbody(*rows),
                aria_label="数据状态",
                cls="w-full table-fixed min-w-[420px]",
            ),
            cls="overflow-x-auto",
        ),
        cls="p-6 bg-white rounded-lg shadow mb-6",
    )


__all__ = ["build_data_status_card", "data_status"]
