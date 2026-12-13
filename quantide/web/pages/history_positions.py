"""历史持仓页面"""

from typing import Any

from fasthtml.common import *
from fasthtml.common import (
    H1,
    Div,
    Form,
    P,
    Table,
    Tbody,
    Td,
    Tr,
)
from starlette.requests import Request

from quantide.core.enums import BrokerKind
from quantide.data.sqlite import db
from quantide.web.components.history_filters import (
    DateRangePicker as DateRangePicker,
)
from quantide.web.components.history_filters import (
    HistoryTableHeader,
    UnselectedHistory,
)
from quantide.web.components.history_filters import (
    _get_active_account as _get_active_account,
)
from quantide.web.layouts.main import MainLayout
from quantide.web.layouts.response import render_layout
from quantide.web.pages.history_common import (
    display_name,
    history_date_range,
    history_rows,
)
from quantide.web.semantic_styles import profit_text


def _get_registry(req: Request) -> Any:
    return req.scope.get("registry")


def PositionTable(positions: list[dict[str, Any]]) -> Any:
    """持仓表格"""
    if not positions:
        return Div(
            P("暂无持仓数据", cls="text-center py-8 text-gray-500"),
            cls="card card--padded",
        )

    return Div(
        Table(
            HistoryTableHeader(
                [
                    "日期",
                    "代码",
                    "名称",
                    "持仓数量",
                    "成本价",
                    "当前价",
                    "市值",
                    "盈亏",
                    "盈亏率",
                ],
                left_columns=3,
            ),
            Tbody(
                *[
                    Tr(
                        Td(pos.get("dt", ""), cls="whitespace-nowrap"),
                        Td(pos.get("asset", ""), cls="font-medium whitespace-nowrap"),
                        Td(pos.get("name", ""), cls="text-gray-500"),
                        Td(f"{pos.get('shares', 0):,}", cls="text-right whitespace-nowrap"),
                        Td(f"{pos.get('cost_price', 0):.2f}", cls="text-right whitespace-nowrap"),
                        Td(
                            f"{pos.get('current_price', 0):.2f}", cls="text-right whitespace-nowrap"
                        ),
                        Td(
                            f"{pos.get('market_value', 0) / 10000:.2f}万",
                            cls="text-right whitespace-nowrap",
                        ),
                        Td(
                            f"{pos.get('pnl', 0) / 10000:.2f}万",
                            cls=(f"text-right whitespace-nowrap {profit_text(pos.get('pnl', 0))}"),
                        ),
                        Td(
                            f"{pos.get('pnl_pct', 0) * 100:.2f}%",
                            cls=(
                                f"text-right whitespace-nowrap {profit_text(pos.get('pnl_pct', 0))}"
                            ),
                        ),
                    )
                    for pos in positions
                ],
                cls="text-sm",
            ),
            cls="q-table",
        ),
        cls="card overflow-x-auto",
    )


def HistoryPositionsPage(
    positions: list[dict[str, Any]], start_date: str, end_date: str, account_name: str = ""
) -> Any:
    """历史持仓页面内容"""
    return Div(
        Div(
            H1("历史持仓", cls="page__title"),
            P(
                f"当前账户: {account_name}" if account_name else "",
                cls="page__subtitle",
            ),
            cls="mb-6",
        ),
        Form(
            DateRangePicker(start_date, end_date),
            action="/trade/positions/history",
            method="GET",
            cls="mb-6",
        ),
        PositionTable(positions),
        cls="px-4 py-6 sm:px-6",
    )


def history_positions_list(request: Request) -> Any:
    """历史持仓列表页面"""
    session = request.scope.get("session", {})
    layout = MainLayout(title="历史持仓", user=session.get("auth"))
    layout.header_active = "交易"
    layout.set_sidebar_active("/trade/positions/history")

    # 获取活动账户
    active = _get_active_account(request)
    if not active:
        return UnselectedHistory(layout, request)

    kind, account_id = active

    # 获取账户名称
    reg = _get_registry(request)
    account_name = account_id
    if reg:
        broker = reg.get(BrokerKind(kind), account_id)
        if broker and hasattr(broker, "portfolio_name"):
            account_name = broker.portfolio_name

    # 获取查询日期范围
    start_date, end_date = history_date_range(request.query_params)

    # 查询持仓数据
    positions = []
    try:
        positions = [
            _history_position_row(row)
            for row in history_rows(db.query_positions, account_id, start_date, end_date)
        ]
    except Exception as e:
        print(f"Failed to query positions: {e}")

    layout.set_main_block(
        lambda: HistoryPositionsPage(positions, start_date, end_date, account_name)
    )
    return render_layout(request, layout)


def _history_position_row(row: Any) -> Any:
    """Build one historical cost and PnL read model."""
    shares = row.get("shares", 0)
    cost_price = row.get("price", 0)  # 成本价
    current_price = row.get("current_price", cost_price)  # 当前价
    market_value = shares * current_price
    cost_value = shares * cost_price
    pnl = market_value - cost_value
    pnl_pct = (pnl / cost_value) if cost_value else 0

    asset = str(row.get("asset", "") or "")
    return {
        "dt": row.get("dt", ""),
        "asset": asset,
        "name": display_name(asset, row.get("name", "")),
        "shares": shares,
        "cost_price": cost_price,
        "current_price": current_price,
        "market_value": market_value,
        "pnl": pnl,
        "pnl_pct": pnl_pct,
    }
