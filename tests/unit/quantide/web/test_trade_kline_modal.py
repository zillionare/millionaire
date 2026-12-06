"""The trade K-line dialog must not rely on native ``<dialog>`` layout."""

from __future__ import annotations

from fasthtml.common import Div, P, to_xml

from quantide.web.pages import strategy_format


def test_modal_overlay_is_a_plain_div() -> None:
    html = to_xml(
        strategy_format._strategy_dialog_modal(
            "标题", Div("内容"), Div("底部"), modal_id="demo-modal"
        )
    )

    assert "q-modal-overlay" in html
    assert "role=\"dialog\"" in html
    assert "aria-modal=\"true\"" in html
    assert "<dialog" not in html


def test_chart_modal_uses_chart_modifier_instead_of_native_dialog() -> None:
    html = to_xml(
        strategy_format._strategy_dialog_modal(
            "成交 K 线",
            Div("图表"),
            Div("底部"),
            modal_id="trade-kline-modal",
            width_cls="max-w-6xl",
        )
    )

    assert "q-modal--chart" in html
    assert "max-w-6xl" not in html
    assert "<dialog" not in html


def test_chart_modal_renders_chart_container_and_side_panel(monkeypatch) -> None:
    """The chart keeps a flexible, min-width-zero container next to the panel."""
    from quantide.web.components.analysis import trade_kline

    payload = {
        "asset": "002078.SZ",
        "name": "测试股",
        "pair": {
            "buy_tid": "t1",
            "sell_tid": "",
            "buy_tm": "2024-06-03 09:30:00",
            "sell_tm": "",
            "buy_dt": "2024-06-03",
            "sell_dt": "",
            "shares": 100,
            "buy_price": 12.5,
            "sell_price": None,
            "buy_amount": 1250,
            "sell_amount": 0,
            "fee": 5,
            "pnl": None,
            "return_rate": None,
            "holding_days": None,
            "status": "open",
            "unrealized_pnl": None,
        },
        "bars": [
            {
                "dt": "2024-06-03",
                "open": 12.0,
                "high": 13.0,
                "low": 11.5,
                "close": 12.5,
                "volume": 1000.0,
                "pct": 0.01,
                "ma": {},
            }
        ],
        "markers": [],
        "ma_periods": [],
        "lookback_bars": 120,
        "initial_bars": 1,
        "post_trend_bars": 0,
        "post_sell_trend": False,
        "features": [],
        "available_panels": ["summary"],
        "active_panel": "summary",
    }

    html = to_xml(trade_kline.render_trade_kline_chart(payload))

    assert "flex-1 min-w-0" in html
    assert "w-72" in html
    assert "shrink-0" in html
