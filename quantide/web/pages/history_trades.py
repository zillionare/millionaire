"""历史成交页面"""

from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    H1,
    Div,
    Form,
    Table,
    Tbody,
    Td,
    Tr,
)
from starlette.requests import Request

from quantide.data.sqlite import db
from quantide.web.components.history_filters import (
    DateRangePicker as DateRangePicker,
)
from quantide.web.components.history_filters import (
    EmptyHistory,
    HistoryTableHeader,
    UnselectedHistory,
)
from quantide.web.components.history_filters import (
    _get_active_account as _get_active_account,
)
from quantide.web.layouts.main import MainLayout
from quantide.web.layouts.response import render_layout
from quantide.web.pages.history_common import (
    history_date_range,
    history_rows,
    history_trade_identity,
)
from quantide.web.semantic_styles import trade_side_text


def TradesTable(trades: list[dict[str, Any]]) -> Any:
    """成交表格"""
    if not trades:
        return EmptyHistory("暂无成交数据")

    return Div(
        Table(
            HistoryTableHeader(
                ["时间", "代码", "名称", "方向", "成交价", "成交量", "成交金额", "手续费"]
            ),
            Tbody(
                *[
                    Tr(
                        Td(trade.get("tm", ""), cls="whitespace-nowrap"),
                        Td(trade.get("asset", ""), cls="font-medium whitespace-nowrap"),
                        Td(trade.get("name", ""), cls="text-gray-500"),
                        Td(
                            trade.get("side", ""),
                            cls=(f"whitespace-nowrap {trade_side_text(trade.get('side'))}"),
                        ),
                        Td(f"{trade.get('price', 0):.2f}", cls="text-right whitespace-nowrap"),
                        Td(f"{trade.get('shares', 0):,}", cls="text-right whitespace-nowrap"),
                        Td(
                            f"{trade.get('amount', 0) / 10000:.2f}万",
                            cls="text-right whitespace-nowrap",
                        ),
                        Td(f"{trade.get('fee', 0):.2f}", cls="text-right whitespace-nowrap"),
                    )
                    for trade in trades
                ],
                cls="text-sm",
            ),
            cls="q-table",
        ),
        cls="card overflow-x-auto",
    )


def history_trades_list(request: Request) -> Any:
    """历史成交列表页面"""
    session = request.scope.get("session", {})
    layout = MainLayout(title="历史成交", user=session.get("auth"))
    layout.header_active = "交易"
    layout.set_sidebar_active("/trade/records/history")

    active = _get_active_account(request)
    if not active:
        return UnselectedHistory(layout, request)

    kind, account_id = active

    start_date, end_date = history_date_range(request.query_params)

    trades = []
    try:
        # 从数据库查询成交记录
        for row in history_rows(db.query_trades_range, account_id, start_date, end_date):
            trades.append(
                {
                    **history_trade_identity(row),
                    "amount": row.get("amount") or 0,
                    "fee": row.get("fee") or 0,
                }
            )
    except Exception as e:
        print(f"Failed to query trades: {e}")

    def main_block() -> Any:
        return Div(
            Div(H1("历史成交", cls="page__title"), cls="mb-6"),
            Form(
                DateRangePicker(start_date, end_date),
                action="/trade/records/history",
                method="GET",
                cls="mb-6",
            ),
            TradesTable(trades),
            cls="px-4 py-6 sm:px-6",
        )

    layout.set_main_block(main_block)
    return render_layout(request, layout)
