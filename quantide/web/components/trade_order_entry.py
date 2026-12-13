"""Trade form and quote information components."""

from fasthtml.common import (
    FT,
    Button,
    Div,
    Form,
    Input,
    Label,
    Option,
    Script,
    Select,
    Span,
)
from monsterui.all import UkIcon

from quantide.config.features import supports_live_trading
from quantide.web.components.trade_toast import TradeToast
from quantide.web.pages.trade_lightning import TradeLightningSidebar, TradeReferencePanel

_trade_toast = TradeToast


def AssetInfoBar(
    total: float = 0,
    cash: float = 0,
    market_value: float = 0,
    principal: float = 0,
) -> FT:
    """Show account values without squeezing their labels on narrow screens."""
    cash_ratio = (cash / total * 100) if total > 0 else 0
    position_ratio = (market_value / total * 100) if total > 0 else 0
    pnl_pct = ((total - principal) / principal * 100) if principal > 0 else 0
    metrics = (
        ("总资产", f"{total / 10000:.2f}万"),
        ("盈亏比例", f"{pnl_pct:+.2f}%"),
        ("现金", f"{cash / 10000:.2f}万"),
        ("现金比", f"{cash_ratio:.1f}%"),
        ("市值", f"{market_value / 10000:.2f}万"),
        ("仓位", f"{position_ratio:.1f}%"),
    )
    return Div(
        *(
            Div(
                Span(label, cls="q-label"),
                Span(value, cls="text-base font-semibold tabular-nums"),
            )
            for label, value in metrics
        ),
        cls="card trade-assets mb-4",
    )


def _asset_field() -> FT:
    return Div(
        Input(
            type="search",
            name="asset_display",
            placeholder="请输入股票名、拼音或者代码",
            aria_label="证券名称、拼音或代码",
            cls="q-input q-input--search w-full min-w-0",
            id="asset-display",
            autocomplete="off",
            hx_get="/trade/search",
            hx_trigger="input changed delay:200ms",
            hx_target="#asset-search-dropdown",
            hx_swap="outerHTML",
            hx_vals='js:{"q": document.getElementById("asset-display").value}',
        ),
        Span(
            UkIcon("search", size=16),
            aria_hidden="true",
            cls="pointer-events-none absolute left-3 top-0 h-9 flex items-center text-gray-500",
        ),
        Input(type="hidden", name="asset", id="asset-code"),
        Div(id="asset-search-dropdown", cls="hidden absolute top-full left-0 right-0 z-50"),
        cls="flex items-center mb-2 relative",
    )


def _price_fields() -> FT:
    return Div(
        Select(
            Option("限价", value="LIMIT", selected=True),
            Option("市价", value="MARKET"),
            name="price_mode",
            aria_label="价格类型",
            cls="q-input w-[88px]",
            id="price-mode-select",
        ),
        Div(
            Input(
                type="text",
                name="price",
                aria_label="委托价格",
                placeholder="价格",
                cls="q-input w-full text-right tabular-nums",
                id="price-input",
            ),
            Div(
                cls="pointer-events-none absolute right-1 top-full pt-1 text-right text-xs",
                id="price-change-hint",
            ),
            cls="relative flex-1",
        ),
        cls="flex items-start gap-2 mb-6",
    )


def _order_size_fields() -> FT:
    row = "grid grid-cols-[88px_minmax(0,1fr)] items-center gap-2 mb-2"
    return Div(
        Div(
            *(
                Label(
                    Input(
                        type="radio",
                        name="order_mode",
                        value=mode,
                        checked=mode == "AMOUNT",
                        cls="w-4 h-4 cursor-pointer",
                        id=f"order-mode-{mode.lower()}",
                    ),
                    Span(label),
                    cls="inline-flex items-center gap-1 cursor-pointer h-8 text-xs font-medium",
                )
                for mode, label in (("AMOUNT", "按金额下单"), ("QUANTITY", "按数量下单"))
            ),
            cls="flex items-center gap-3 mb-2",
        ),
        Div(
            Label(
                "买入金额（万元）",
                fr="value-input",
                cls="q-label whitespace-nowrap",
                id="value-label",
            ),
            Input(
                type="text",
                name="value",
                cls="q-input w-full text-right tabular-nums",
                id="value-input",
            ),
            cls=row,
        ),
        Div(
            Span("预估数量 (股)", cls="q-label"),
            Div(cls="q-input flex items-center justify-end tabular-nums", id="est-shares"),
            cls=row,
        ),
        Div(
            *(
                Button(label, type="button", cls="pos-btn q-btn q-btn--sm", data_fraction=fraction)
                for label, fraction in (
                    ("1/4", "0.25"),
                    ("1/3", "0.3333"),
                    ("1/2", "0.5"),
                    ("全仓", "1.0"),
                )
            ),
            cls="grid grid-cols-4 gap-2 mb-2",
        ),
    )


def _order_panel(portfolio_id: str, kind: str) -> FT:
    return Div(
        _asset_field(),
        _price_fields(),
        _order_size_fields(),
        Input(type="hidden", name="side", value="BUY", id="side-input"),
        Input(type="hidden", name="account_kind", value=kind, id="account-kind-input"),
        Input(type="hidden", name="account_id", value=portfolio_id, id="account-id-input"),
        Div(
            Button(
                Span("*", cls="absolute top-0 left-2 text-xs", id="buy-star"),
                "买入",
                type="button",
                cls="q-btn q-btn--buy relative w-full",
                id="btn-buy",
                data_side="BUY",
                aria_pressed="true",
            ),
            Button(
                Span("*", cls="absolute top-0 left-2 text-xs hidden", id="sell-star"),
                "卖出",
                type="button",
                cls="q-btn q-btn--sell relative w-full opacity-60",
                id="btn-sell",
                data_side="SELL",
                aria_pressed="false",
            ),
            cls="grid grid-cols-2 gap-2 pt-1",
        ),
        Input(type="submit", cls="hidden", id="form-submit"),
        id="trade-order-panel",
        cls="min-w-0",
    )


def _quick_price_button(pct: int) -> FT:
    limit = abs(pct) == 10
    label = {10: "涨停", -10: "跌停"}.get(pct, f"{pct}%")
    return Button(
        Span(label, cls="text-sm font-medium leading-tight whitespace-nowrap"),
        Span(cls="quick-price-display text-xs leading-tight tabular-nums"),
        type="button",
        cls="quick-price-btn aspect-square q-btn flex-col gap-1",
        data_pct=str(pct / 100),
        data_market_order="true" if limit else "false",
        disabled=True,
    )


def _quick_prices() -> FT:
    return Div(
        Div(
            *(
                _quick_price_button(pct)
                for i in range(5)
                for pct in (10 - i, 5 - i, -1 - i, -6 - i)
            ),
            id="quick-price-grid",
            cls="grid grid-cols-4 gap-1.5",
        ),
        cls="trade-dial min-w-0",
    )


def LightningTradePanel(
    portfolio_id: str,
    kind: str,
    cash: float = 0,
    total: float = 0,
    is_live: bool = True,
) -> FT:
    """Reserve the lightning sidebar for live accounts in supported editions."""
    live = is_live and supports_live_trading()
    return Div(
        Div(
            "仿真策略通常会自动下单。若策略运行异常、未能提交委托，可在这里手动补单。"
            "补单前请先核对委托和成交记录，避免重复下单。",
            role="note",
            cls="mb-3 text-sm text-gray-600",
        )
        if not live
        else None,
        Form(
            Div(
                _order_panel(portfolio_id, kind),
                _quick_prices(),
                Div(
                    TradeReferencePanel(),
                    TradeLightningSidebar(portfolio_id) if live else None,
                    cls="min-w-0" if live else "trade-paper-quotes",
                ),
                cls="trade-order-grid",
            ),
            Script(src="/static/trade-panel.js"),
            hx_post="/trade/order",
            hx_target="#trade-toast-slot",
            id="trade-form",
            data_cash=str(cash),
            data_total=str(total),
        ),
        cls="card trade-ticket mb-4",
    )
