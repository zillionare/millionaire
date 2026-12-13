"""Shared session selection and date range controls for account history."""

import datetime
from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    Button,
    Div,
    Input,
    Label,
    P,
    Th,
    Thead,
    Tr,
)
from starlette.requests import Request

from quantide.web.layouts.response import render_layout


def _get_active_account(req: Request) -> tuple[str, str] | None:
    """获取当前活动账户"""
    session = req.scope.get("session", {})
    kind = session.get("active_account_kind")
    account_id = session.get("active_account_id")
    if kind and account_id:
        return kind, account_id
    return None


def DateRangePicker(start_date: str = "", end_date: str = "") -> Any:
    """日期范围选择器"""
    today = datetime.date.today().isoformat()
    if not start_date:
        start_date = today
    if not end_date:
        end_date = today

    return Div(
        Div(
            Label("开始日期", cls="q-label", **{"for": "history-start-date"}),
            Input(
                type="date",
                name="start_date",
                id="history-start-date",
                value=start_date,
                cls="q-input",
            ),
            cls="flex min-w-0 flex-1 flex-col sm:flex-none",
        ),
        Div(
            Label("结束日期", cls="q-label", **{"for": "history-end-date"}),
            Input(
                type="date",
                name="end_date",
                id="history-end-date",
                value=end_date,
                cls="q-input",
            ),
            cls="flex min-w-0 flex-1 flex-col sm:flex-none sm:ml-3",
        ),
        Button(
            "查询",
            type="submit",
            cls="q-btn sm:ml-3",
        ),
        cls="flex flex-col gap-3 mb-6 sm:flex-row sm:flex-wrap sm:items-end sm:gap-0",
    )


def UnselectedHistory(layout: Any, request: Request) -> Any:
    """Render the common empty state before an account has been selected."""
    layout.set_main_block(
        lambda: Div(
            P("请先选择活动账户", cls="text-center py-8 text-gray-500"),
            cls="card card--padded m-6",
        )
    )
    return render_layout(request, layout)


def HistoryTableHeader(labels: Any, left_columns: Any = 4) -> Any:
    """Render account-history columns with consistent alignment."""
    return Thead(
        Tr(
            *[
                Th(label, cls="text-left" if i < left_columns else "text-right")
                for i, label in enumerate(labels)
            ],
            cls="text-sm",
        )
    )


def EmptyHistory(message: Any) -> Any:
    return Div(
        P(message, cls="text-center py-8 text-gray-500"),
        cls="card card--padded",
    )
