"""Deterministic ``on_bar`` publishing -> durable signal upgrade.

These drive the real strategy method and the real store, with an explicit
pending-intent event instead of sleeping: the retry ``on_bar`` runs only after
the test has flipped the data-availability event.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    READY,
    StrategySignalStore,
    record_decision,
)
from quantide.strategies.example.ml_momentum_reversal import MLMomentumReversalStrategy

SIGNAL_DATE = dt.date(2026, 11, 20)
SLOT = "2026-11-20"


class _Broker:
    """Minimal broker: no positions, no cash, no backtest markers."""

    def __init__(self) -> None:
        self.positions: dict[str, object] = {}
        self.cash = 0.0
        self.trades: list[object] = []

    async def sell(self, asset, qty, price=0, order_time=None):  # pragma: no cover - unused
        return SimpleNamespace(trades=[], asset=asset)

    async def buy_amount(self, asset, cash, price=0, order_time=None):  # pragma: no cover
        return SimpleNamespace(trades=[], asset=asset)


def _strategy(data_ready: asyncio.Event) -> MLMomentumReversalStrategy:
    strategy = MLMomentumReversalStrategy(
        _Broker(), {"top_k": 2, "fill_timing": "next_open", "symbol": "000001.SZ"}
    )
    strategy._in_decision_window = lambda tm: True  # type: ignore[method-assign]
    strategy._resolve_signal_date = lambda tm: SIGNAL_DATE  # type: ignore[method-assign]
    cutoff = {"value": dt.date(2026, 11, 19)}

    def _rank(tm: dt.datetime):
        if not data_ready.is_set():
            strategy._data_missing = True
            strategy._decision_waiting_on = "实盘行情缺失：今日无行情"
            return [], {}, {}
        strategy._rank_data_cutoff = cutoff["value"]
        return (
            [
                {"rank": 1, "asset": "600001.SH", "name": "甲", "ml_score": 1.0},
                {"rank": 2, "asset": "300001.SZ", "name": "乙", "ml_score": 0.5},
            ],
            {},
            {},
        )

    strategy._rank_for_bar = _rank  # type: ignore[method-assign]
    return strategy


def _set_cutoff(strategy: MLMomentumReversalStrategy, value: dt.date) -> None:
    """Parameterise the stub ranking's visible data cutoff (test helper)."""
    rank = strategy._rank_for_bar

    def _rank(tm: dt.datetime):
        result = rank(tm)
        strategy._rank_data_cutoff = value
        return result

    strategy._rank_for_bar = _rank  # type: ignore[method-assign]


@pytest.fixture
def store(tmp_path) -> StrategySignalStore:
    return StrategySignalStore(tmp_path / "signals.db")


def _tick(strategy: MLMomentumReversalStrategy) -> None:
    asyncio.run(strategy.on_bar(dt.datetime(2026, 11, 20, 14, 57)))


def _record(strategy, store) -> bool:
    return record_decision(
        strategy,
        runtime_id="paper:p1",
        portfolio_id="p1",
        source=ACTUAL,
        slot=SLOT,
        store=store,
    )


def test_waiting_slot_upgrades_to_ready_on_the_retry(store) -> None:
    """``awaiting_data`` must not permanently mask a later successful retry."""
    ready = asyncio.Event()
    strategy = _strategy(ready)

    _tick(strategy)
    assert _record(strategy, store) is True
    waiting = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert waiting is not None and waiting.status == AWAITING_DATA
    assert waiting.error == "实盘行情缺失：今日无行情"
    # The retryable decision is not replaced by an "empty" one while it stands,
    # so it is never silently cleared before the later success upgrades it.
    assert strategy._decision is not None
    assert strategy._decision["status"] == "awaiting_data"

    ready.set()
    _tick(strategy)
    assert strategy._decision is not None and strategy._decision["status"] == "ready"
    assert _record(strategy, store) is True

    upgraded = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert upgraded is not None
    assert upgraded.status == READY
    assert [item["asset"] for item in upgraded.candidates] == ["600001.SH", "300001.SZ"]
    assert upgraded.targets == ("600001.SH", "300001.SZ")
    assert upgraded.error == ""


def test_ready_slot_is_not_rewritten_by_a_later_tick(store) -> None:
    ready = asyncio.Event()
    ready.set()
    strategy = _strategy(ready)

    _tick(strategy)
    assert _record(strategy, store) is True
    first = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert first is not None and first.status == READY

    # Same finished slot, different ranking: the stored record must not change.
    strategy._rank_for_bar = lambda tm: (
        [{"rank": 1, "asset": "000002.SZ", "name": "丙", "ml_score": 9.0}],
        {},
        {},
    )  # type: ignore[method-assign]
    strategy._last_executed_signal_date = None
    _tick(strategy)
    _record(strategy, store)

    unchanged = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert unchanged is not None
    assert [item["asset"] for item in unchanged.candidates] == ["600001.SH", "300001.SZ"]


def test_a_restarted_engine_does_not_reuse_the_previous_decision(store) -> None:
    """A new engine object starts with no decision, so nothing is recorded for it."""
    ready = asyncio.Event()
    ready.set()
    first = _strategy(ready)
    _tick(first)
    _record(first, store)

    restarted = _strategy(ready)  # fresh object: no ``_decision`` yet
    assert _record(restarted, store) is False

    stored = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert stored is not None
    assert [item["asset"] for item in stored.candidates] == ["600001.SH", "300001.SZ"]


def test_decision_carries_the_real_data_cutoff_not_the_trade_date(store) -> None:
    ready = asyncio.Event()
    ready.set()
    strategy = _strategy(ready)
    _set_cutoff(strategy, dt.date(2026, 11, 19))

    _tick(strategy)
    _record(strategy, store)

    stored = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert stored is not None
    assert stored.signal_date == SLOT
    assert stored.data_cutoff == "2026-11-19"


def test_unknown_data_cutoff_is_stored_empty(store) -> None:
    ready = asyncio.Event()
    strategy = _strategy(ready)  # no data, so no cutoff is known

    _tick(strategy)
    _record(strategy, store)

    stored = store.get("paper:p1", source=ACTUAL, slot=SLOT)
    assert stored is not None
    assert stored.data_cutoff == ""
