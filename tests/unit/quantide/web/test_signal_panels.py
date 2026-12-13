"""Both signal entry points read the durable record, not a re-run selection."""

from __future__ import annotations

import pytest
from fasthtml.common import to_xml

from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    EMPTY,
    FAILED,
    READY,
    SHADOW,
    StrategySignalStore,
)
from quantide.web.components.signal_panels import ShadowSignalPanel, TradeSignalPanel


@pytest.fixture
def store(tmp_path, monkeypatch) -> StrategySignalStore:
    from quantide.service import strategy_signals
    from quantide.web.components import signal_panels

    instance = StrategySignalStore(tmp_path / "signals.db")
    monkeypatch.setattr(signal_panels, "store_for", lambda _path: instance)
    monkeypatch.setattr(strategy_signals, "store_for", lambda _path: instance)
    return instance


def _write(store: StrategySignalStore, **overrides) -> None:
    payload = {
        "runtime_id": "paper:p1:ml",
        "portfolio_id": "p1",
        "source": ACTUAL,
        "slot": "2026-11-20",
        "signal_date": "2026-11-20",
        "status": READY,
        "candidates": [
            {"rank": 1, "asset": "600001.SH", "name": "甲", "ml_score": 0.42, "board": "主板"},
            {"rank": 2, "asset": "300001.SZ", "name": "乙", "ml_score": 0.11, "board": "创业板"},
        ],
        "targets": ["600001.SH", "300001.SZ"],
        "generated_at": "2026-11-20T14:57:03",
        "data_cutoff": "2026-11-20",
    }
    payload.update(overrides)
    store.record(**payload)


def test_trade_panel_renders_the_persisted_ranking_and_timing(store) -> None:
    _write(store)

    html = to_xml(TradeSignalPanel("p1"))

    assert "data-trade-signal" in html
    assert "已生成信号" in html
    assert "14:57:03" in html and "交易日" in html
    assert "闭合槽" not in html and "数据截止" not in html
    assert "+0.420<" in html and "计划持有" not in html
    assert "600001.SH" in html and "300001.SZ" in html
    assert html.index("600001.SH") < html.index("300001.SZ")


def test_trade_panel_distinguishes_no_record_from_empty(store) -> None:
    assert "尚无记录" in to_xml(TradeSignalPanel("p1"))

    _write(store, status=EMPTY, candidates=[], targets=[])
    html = to_xml(TradeSignalPanel("p1"))

    assert "已完成，无候选" in html
    assert "600001.SH" not in html


def test_trade_panel_shows_awaiting_data_and_failure(store) -> None:
    _write(store, status=AWAITING_DATA, candidates=[])
    assert "等待数据" in to_xml(TradeSignalPanel("p1"))

    _write(store, slot="2026-11-21", signal_date="2026-11-21", status=FAILED, error="行情缺失")
    html = to_xml(TradeSignalPanel("p1"))
    assert "生成失败" in html
    assert "行情缺失" in html


def test_shadow_panel_is_independent_of_the_actual_panel(store) -> None:
    _write(store, source=ACTUAL, candidates=[{"rank": 1, "asset": "600001.SH"}])
    _write(
        store,
        source=SHADOW,
        candidates=[{"rank": 1, "asset": "300001.SZ"}],
        generated_at="2026-11-20T15:04:00",
        data_cutoff="2026-11-20",
    )

    actual_html = to_xml(TradeSignalPanel("p1"))
    shadow_html = to_xml(ShadowSignalPanel("p1", "2026-11-20"))

    assert "data-shadow-signal" in shadow_html
    assert "300001.SZ" in shadow_html and "600001.SH" not in shadow_html
    assert "600001.SH" in actual_html and "300001.SZ" not in actual_html
    assert "2026-11-20T15:04:00" in shadow_html


def test_shadow_panel_reports_missing_record_for_a_slot(store) -> None:
    _write(store, source=ACTUAL)

    html = to_xml(ShadowSignalPanel("p1", "2026-11-20"))

    assert "尚无记录" in html
    assert "600001.SH" not in html


def test_panels_do_not_recompute_any_selection(store, monkeypatch) -> None:
    """Rendering must never call a strategy selection path."""
    import quantide.strategies.example.lightgbm_1d as ml

    monkeypatch.setattr(
        ml.LightGBM1DStrategy,
        "select_stocks",
        classmethod(lambda cls, *a, **k: pytest.fail("page re-ran the selection")),
    )
    _write(store)
    _write(store, source=SHADOW)

    assert "600001.SH" in to_xml(TradeSignalPanel("p1"))
    assert "600001.SH" in to_xml(ShadowSignalPanel("p1"))


def test_trade_tabs_expose_the_signal_entry_only_with_an_account(store) -> None:
    from quantide.web.components.trade_tables import PositionsOrdersTabs

    _write(store)

    with_account = to_xml(PositionsOrdersTabs([], [], "signals", portfolio_id="p1"))
    without_account = to_xml(PositionsOrdersTabs([], [], "positions"))

    assert 'data-tab="signals"' in with_account
    assert 'data-active-tab="signals"' in with_account
    assert "600001.SH" in with_account
    assert 'data-tab="signals"' not in without_account


def test_tracking_page_has_a_shadow_signal_entry(store, tmp_path, monkeypatch) -> None:
    from starlette.requests import Request

    import quantide.web.pages.tracking as tracking
    from quantide.service.strategy_tracking import TrackingStore

    monkeypatch.setattr(tracking, "tracking_store", TrackingStore(tmp_path / "track.db"))
    req = Request(
        {
            "type": "http",
            "path": "/tracking/p1",
            "query_string": b"view=signals",
            "headers": [],
            "path_params": {"portfolio_id": "p1"},
        }
    )
    response = tracking.tracking_page(req)

    assert "影子运行信号" in response.body.decode()


def test_shadow_section_shows_the_pending_slot_not_an_older_success(store, monkeypatch) -> None:
    """A newer slot waiting for data is current; an older success cursor must not hide it."""
    from types import SimpleNamespace

    import quantide.service.strategy_signals as signals_module
    import quantide.web.pages.tracking as tracking

    _write(store, slot="2026-11-19", signal_date="2026-11-19")
    _write(
        store,
        source=SHADOW,
        slot="2026-11-20",
        signal_date="2026-11-20",
        status=AWAITING_DATA,
        candidates=[],
        targets=[],
        error="今日行情未就绪",
    )
    monkeypatch.setattr(signals_module, "store_for", lambda _path: store)
    monkeypatch.setattr(tracking, "tracking_store", SimpleNamespace(path=store.path))

    html = to_xml(
        tracking._shadow_signal_section(
            "p1",
            {"bar_interval": "1d", "last_tracking_date": "2026-11-19"},
        )
    )

    assert "2026-11-20" in html
    assert "等待数据" in html
    assert "今日行情未就绪" in html


def test_panel_renders_an_unknown_data_cutoff_as_unknown(store) -> None:
    _write(store, data_cutoff="")

    html = to_xml(TradeSignalPanel("p1"))

    assert "数据截止" in html
    assert "未知" in html


def test_panel_states_that_a_period_produces_no_selection(store) -> None:
    from quantide.service.strategy_signals import UNSUPPORTED, UNSUPPORTED_REASON

    _write(
        store,
        status=UNSUPPORTED,
        candidates=[],
        targets=[],
        error=UNSUPPORTED_REASON,
        bar_interval="30m",
    )

    html = to_xml(TradeSignalPanel("p1", bar_interval="30m"))

    assert "该周期不做选股" in html
    assert UNSUPPORTED_REASON in html
    assert "已生成信号" not in html


def test_panels_pair_the_actual_and_shadow_on_the_same_slot(store) -> None:
    _write(store, slot="2026-11-20", signal_date="2026-11-20")
    _write(
        store,
        source=SHADOW,
        slot="2026-11-20",
        signal_date="2026-11-20",
        candidates=[{"rank": 1, "asset": "300001.SZ"}],
    )
    _write(
        store,
        source=SHADOW,
        slot="2026-11-21",
        signal_date="2026-11-21",
        candidates=[{"rank": 1, "asset": "000002.SZ"}],
    )

    actual_html = to_xml(TradeSignalPanel("p1", "2026-11-20"))
    shadow_html = to_xml(ShadowSignalPanel("p1", "2026-11-20"))

    assert "600001.SH" in actual_html
    assert "300001.SZ" in shadow_html
    assert "000002.SZ" not in shadow_html


def test_trade_tabs_read_the_account_bar_interval(store) -> None:
    """A 30m account must not be shown the 1d panel's "尚无记录"."""
    from quantide.web.components.trade_tables import PositionsOrdersTabs

    _write(store, bar_interval="30m", slot="2026-11-20T10:00:00+08:00")

    thirty = to_xml(
        PositionsOrdersTabs([], [], active_tab="signals", portfolio_id="p1", bar_interval="30m")
    )
    daily = to_xml(
        PositionsOrdersTabs([], [], active_tab="signals", portfolio_id="p1", bar_interval="1d")
    )

    assert 'data-signal-status="ready"' in thirty
    assert "600001.SH" in thirty
    assert 'data-signal-status="none"' in daily
