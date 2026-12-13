"""Regression tests for the shared report pagination control.

Covers the user feedback round 3/4: daily positions paginate by trading day
without splitting a day, and the trade-detail pager uses the shared control
with readable, narrow-screen-safe markup instead of `uk-btn btn btn-xs`.
"""

from __future__ import annotations

from types import SimpleNamespace

from fasthtml.common import to_xml

from quantide.web.components.pagination import (
    PaginationBar,
    paginate_groups,
    split_into_groups,
)
from quantide.web.pages import strategy as strategy_page
from quantide.web.pages import strategy_log_views, strategy_report_views


def _position_rows(days: int, per_day: int) -> list[dict[str, object]]:
    rows = []
    for day in range(days):
        for index in range(per_day):
            rows.append(
                {
                    "dt": f"2024-01-{day + 1:02d}",
                    "asset": f"00000{day}{index}.SZ",
                    "shares": 100.0,
                    "avail": 100.0,
                    "price": 10.0 + index,
                    "mv": 1000.0,
                    "profit": float(index),
                }
            )
    return rows


def _render_report(monkeypatch, *, query, positions, trades=None) -> str:
    monkeypatch.setattr(
        strategy_report_views, "_resolve_backtest_status", lambda pid: ("finished", "")
    )
    monkeypatch.setattr(strategy_report_views, "_build_metrics_payload", lambda pid: {})
    monkeypatch.setattr(strategy_report_views, "_build_date_axis", lambda pid: [])
    monkeypatch.setattr(
        strategy_report_views,
        "_build_series_payload",
        lambda pid, axis: {
            "date_axis": [],
            "total": [],
            "benchmark": [],
            "daily_pnl": [],
            "trade_count": [],
        },
    )
    monkeypatch.setattr(strategy_report_views, "_build_trade_pair_rows", lambda pid: trades or [])
    monkeypatch.setattr(strategy_report_views, "_build_daily_positions", lambda pid: positions)
    monkeypatch.setattr(strategy_report_views, "_build_log_rows", lambda pid, limit=200: [])
    monkeypatch.setattr(
        strategy_log_views,
        "_build_log_meta",
        lambda pid: {"save_requested": False, "saved": False, "saved_path": ""},
    )
    return to_xml(
        strategy_page.backtest_result(
            SimpleNamespace(query_params=query),
            {"auth": "admin"},
            "demo-pf",
        )
    )


def _trade_rows(count: int) -> list[dict[str, object]]:
    return [
        {
            "asset": f"0000{index:02d}.SZ",
            "buy_tm": "2024-01-02 09:30:00",
            "sell_tm": "2024-01-10 14:55:00",
            "buy_amount": 100.0,
            "sell_amount": 110.0,
            "pnl": 10.0,
            "unrealized_pnl": None,
            "return_rate": 0.1,
            "fee": 1.0,
            "status": "closed",
            "buy_tid": f"tid-{index}",
            "sell_tid": f"sell-{index}",
        }
        for index in range(count)
    ]


def test_paginate_groups_never_splits_a_day_across_pages() -> None:
    rows = _position_rows(days=3, per_day=4)

    first, page, total_pages, total_groups = paginate_groups(rows, 1, group_key="dt", page_size=2)

    assert page == 1
    assert total_pages == 2
    assert total_groups == 3
    assert [row["dt"] for row in first] == ["2024-01-01"] * 4 + ["2024-01-02"] * 4


def test_paginate_groups_clamps_out_of_range_pages() -> None:
    rows = _position_rows(days=3, per_day=1)

    _, page, total_pages, _ = paginate_groups(rows, 99, group_key="dt", page_size=2)
    assert (page, total_pages) == (2, 2)

    _, page, total_pages, _ = paginate_groups(rows, -5, group_key="dt", page_size=2)
    assert (page, total_pages) == (1, 2)


def test_split_into_groups_keeps_input_order() -> None:
    rows = [{"dt": "b"}, {"dt": "a"}, {"dt": "b"}]
    groups = split_into_groups(rows, "dt")
    assert [[row["dt"] for row in group] for group in groups] == [["b", "b"], ["a"]]


def test_positions_tab_paginates_whole_trading_days(monkeypatch) -> None:
    html = _render_report(
        monkeypatch,
        query={"tab": "positions", "page": "1"},
        positions=_position_rows(days=12, per_day=2),
    )

    assert "第 1/2 页 · 共 12 个交易日" in html
    assert strategy_report_views.POSITION_DAYS_PAGE_SIZE == 10
    # Page one holds exactly ten whole days, so day 11 does not leak in.
    assert "2024-01-10" in html
    assert "2024-01-11" not in html


def test_positions_tab_keeps_all_rows_of_the_boundary_day(monkeypatch) -> None:
    positions = _position_rows(days=12, per_day=3)
    html = _render_report(monkeypatch, query={"tab": "positions", "page": "2"}, positions=positions)

    assert "第 2/2 页 · 共 12 个交易日" in html
    # The last two days stay grouped together; no day is left behind on page one.
    assert "2024-01-11" in html and "2024-01-12" in html
    assert html.count("00000110.SZ") == 1


def test_positions_pagination_links_keep_tab_and_page(monkeypatch) -> None:
    html = _render_report(
        monkeypatch,
        query={"tab": "positions", "page": "1"},
        positions=_position_rows(days=12, per_day=1),
    )

    assert 'href="/strategy/backtest/demo-pf?tab=positions&amp;page=2"' in html
    assert 'action="/strategy/backtest/demo-pf"' in html
    assert '<input type="hidden" name="tab" value="positions">' in html


def test_trade_detail_pager_uses_shared_markup_and_keeps_sort(monkeypatch) -> None:
    html = _render_report(
        monkeypatch,
        query={"tab": "trades", "page": "2", "sort": "return", "dir": "desc"},
        positions=[],
        trades=_trade_rows(150),
    )

    assert "第 2/3 页 · 共 150 笔成交对" in html
    assert 'class="q-pagination"' in html
    assert "uk-btn btn btn-xs" not in html
    assert 'class="btn btn-xs' not in html
    assert (
        'href="/strategy/backtest/demo-pf?tab=trades&amp;page=1&amp;sort=return&amp;dir=desc"'
        in html
    )
    assert 'name="sort" value="return"' in html
    assert 'name="dir" value="desc"' in html
    assert html.count("trade/kline/modal") == 50


def test_pagination_control_renders_compact_disabled_edges() -> None:
    html = to_xml(
        PaginationBar(
            page=1,
            total_pages=1,
            summary="第 1/1 页 · 共 0 笔成交对",
            url=lambda page: f"?page={page}",
            jump_action="/report",
            hidden_fields=[("tab", "trades")],
        )
    )

    assert 'class="q-input q-input--sm q-page-jump__input"' in html
    assert 'class="q-btn q-btn--sm"' in html
    assert 'aria-disabled="true" class="q-page-link q-page-link--disabled"' in html
    assert "input-bordered" not in html
    assert "w-16" not in html
    assert 'enctype="application/x-www-form-urlencoded"' in html


def test_pagination_control_windows_to_five_pages() -> None:
    html = to_xml(
        PaginationBar(
            page=8,
            total_pages=20,
            summary="第 8/20 页",
            url=lambda page: f"?page={page}",
        )
    )

    for number in (6, 7, 8, 9, 10):
        assert f'aria-label="第 {number} 页"' in html or f">{number}<" in html
    assert 'aria-label="第 5 页"' not in html
    assert 'aria-label="第 11 页"' not in html
