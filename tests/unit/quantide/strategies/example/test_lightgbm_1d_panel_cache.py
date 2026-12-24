"""Panel cache and attribution-replay contracts for the LightGBM 1D example."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from quantide.strategies.example import _ml_panel
from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy


class _StubCalendar:
    day_frames = ("stub",)

    def __init__(self, days: list[dt.date]) -> None:
        self._days = sorted(days)

    def _index(self, day: dt.date) -> int:
        for index, value in enumerate(self._days):
            if value >= day:
                return index
        return len(self._days)

    def day_shift(self, day: dt.date, offset: int) -> dt.date:
        index = max(0, min(len(self._days) - 1, self._index(day) + offset))
        return self._days[index]

    def shift(self, day: dt.date, offset: int, frame_type: Any = None) -> dt.date:
        return self.day_shift(day, offset)

    def get_frames(self, start: dt.date, end: dt.date, frame_type: Any = None) -> list[dt.date]:
        return [day for day in self._days if start <= day <= end]


def _days(start: dt.date, count: int) -> list[dt.date]:
    out: list[dt.date] = []
    cursor = start
    while len(out) < count:
        if cursor.weekday() < 5:
            out.append(cursor)
        cursor += dt.timedelta(days=1)
    return out


def _panel(day: dt.date) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [day, day],
            "asset": ["600001.SH", "600002.SH"],
            "close": [10.0, 20.0],
        }
    )


def _strategy(monkeypatch: pytest.MonkeyPatch, days: list[dt.date]) -> LightGBM1DStrategy:
    from quantide.strategies.example import lightgbm_1d

    calendar = _StubCalendar(days)
    monkeypatch.setattr(lightgbm_1d, "calendar", calendar)
    monkeypatch.setattr("quantide.strategies.example._ml_explanation.calendar", calendar)
    broker = SimpleNamespace(_bt_end=days[-1], positions={}, cash=0.0)
    return LightGBM1DStrategy(broker, {"universe_rebalance_days": 20})


def test_panel_end_is_the_last_bar_not_the_prefetch_window(monkeypatch) -> None:
    """``_panel_end`` 必须取面板真实最后一根 bar，而不是未来预取终点。"""
    days = _days(dt.date(2024, 1, 1), 40)
    strategy = _strategy(monkeypatch, days)
    panel = _panel(days[3])

    _ml_panel.remember_panel(strategy, panel, days[0], None)

    assert strategy._panel_end == days[3]
    assert strategy._panel_end < strategy._panel_end_for(days[0])
    assert _ml_panel.panel_covers(strategy._cached_norm_panel, days[3])
    assert not _ml_panel.panel_covers(strategy._cached_norm_panel, days[4])


def test_cached_panel_without_the_signal_date_is_not_a_hit(monkeypatch) -> None:
    """模块级缓存里最大日期早于信号日的面板不能当作命中。"""
    days = _days(dt.date(2024, 1, 1), 40)
    strategy = _strategy(monkeypatch, days)
    signal_date = days[5]
    panel_key = strategy._panel_cache_key(signal_date)
    strategy._universe_start = signal_date
    strategy._universe_end = strategy._universe_window_end(signal_date)
    _ml_panel.store_panel_entry(strategy, _panel(days[4]), panel_key, signal_date)

    assert strategy._restore_cached_panel(signal_date, panel_key) is False
    assert strategy._cached_norm_panel is None

    fresh_key = strategy._panel_cache_key(days[4])
    strategy._universe_start = days[4]
    strategy._universe_end = strategy._universe_window_end(days[4])
    _ml_panel.store_panel_entry(strategy, _panel(days[4]), fresh_key, days[4])
    assert strategy._restore_cached_panel(days[4], fresh_key) is True
    assert strategy._panel_end == days[4]


def test_cached_panel_restores_the_universe_window_it_was_built_with(monkeypatch) -> None:
    """恢复缓存面板时必须同时恢复它的选股池窗口，避免跨窗口错配。"""
    days = _days(dt.date(2024, 1, 1), 40)
    writer = _strategy(monkeypatch, days)
    signal_date = days[0]
    panel_key = writer._panel_cache_key(signal_date)
    writer._universe_start = days[0]
    writer._universe_end = days[20]
    writer._universe_assets = ["600001.SH", "600002.SH"]
    _ml_panel.store_panel_entry(writer, _panel(days[0]), panel_key, signal_date)

    reader = _strategy(monkeypatch, days)
    assert reader._restore_cached_panel(days[0], panel_key) is True
    assert reader._universe_start == days[0]
    assert reader._universe_end == days[20]
    assert reader._universe_assets == ["600001.SH", "600002.SH"]
    assert reader._live_universe_assets == {"600001.SH", "600002.SH"}


def test_backtest_universe_window_is_reused_between_rebalances(monkeypatch) -> None:
    """窗口内的每个信号日复用同一选股池，越过窗口后才重新选池。"""
    days = _days(dt.date(2024, 1, 1), 40)
    strategy = _strategy(monkeypatch, days)
    calls: list[dt.date] = []

    def _select(_strategy: Any, signal_date: dt.date) -> list[str]:
        calls.append(signal_date)
        return ["600001.SH"]

    monkeypatch.setattr(_ml_panel, "_select_universe_now", _select)

    first = _ml_panel.select_universe(strategy, days[0])
    inside = _ml_panel.select_universe(strategy, days[5])
    beyond = _ml_panel.select_universe(strategy, days[21])

    assert first == inside == beyond == ["600001.SH"]
    assert calls == [days[0], days[21]]
    assert strategy._universe_end == strategy._universe_window_end(days[21])


def test_live_universe_window_spans_the_rebalance_cycle(monkeypatch) -> None:
    """实盘没有回测结束日，选股池窗口仍按 universe_rebalance_days 跨日复用。"""
    days = _days(dt.date(2024, 1, 1), 40)
    strategy = _strategy(monkeypatch, days)
    strategy.broker._bt_end = None
    calls: list[dt.date] = []

    def _select(_strategy: Any, signal_date: dt.date) -> list[str]:
        calls.append(signal_date)
        return ["600001.SH"]

    monkeypatch.setattr(_ml_panel, "_select_universe_now", _select)

    _ml_panel.select_universe(strategy, days[0])
    _ml_panel.select_universe(strategy, days[5])

    assert calls == [days[0]]
    assert strategy._universe_end == days[20]
    # 实盘的面板窗口本身仍被截断到信号日，只有选股池窗口跨日。
    assert strategy._panel_end_for(days[0]) == days[0]


def test_locked_pool_does_not_reuse_warmup_or_another_pool(monkeypatch):
    days = _days(dt.date(2024, 1, 1), 40)
    strategy = _strategy(monkeypatch, days)
    keys = {strategy._panel_cache_key(days[1])}
    for anchor, symbol in [(0, "600001.SH"), (1, "600001.SH"), (1, "600002.SH")]:
        strategy._paper_pool_key = (days[anchor], (symbol,))
        keys.add(strategy._panel_cache_key(days[1]))
    assert len(keys) == 4
