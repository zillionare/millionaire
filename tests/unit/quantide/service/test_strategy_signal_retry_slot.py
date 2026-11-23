"""A retried 30m slot must keep the fills its successful attempt produced.

The first attempt can legitimately end ``awaiting_data``: the closed bar's
minute data has not been published yet.  That attempt already wrote the
*factual* account snapshot for the slot.  When a later tick retries the same
slot and finally places an order, the fill has to reach the actual ledger -
otherwise the trade is invisible to the tracking page and to the shadow
comparison.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

import pytest

from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    READY,
    store_for,
)
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text

COMPLETED = dt.datetime(2026, 11, 20, 10, 0)
SLOT = bar_slot_text(COMPLETED)


class _RetryBroker:
    """Broker whose trade list only grows after the retry actually trades."""

    def __init__(self) -> None:
        self.positions: dict[str, object] = {}
        self.asset = SimpleNamespace(total=10000.0, cash=10000.0, market_value=0.0)
        self.trades: list[SimpleNamespace] = []
        # The fill belongs to the bar that just closed, so its timestamp is the
        # bar boundary (a later timestamp would correctly be excluded).
        self._retry_fill = SimpleNamespace(
            tid="retry-fill-1",
            tm=COMPLETED,
            to_dict=lambda: {
                "tid": "retry-fill-1",
                "tm": COMPLETED.isoformat(),
                "asset": "600001.SH",
                "shares": 100,
                "price": 10.0,
            },
        )

    def query_trades(self) -> list[SimpleNamespace]:
        return list(self.trades)


class _RetryStrategy:
    """Publishes ``awaiting_data`` first, then ``ready`` plus a fill."""

    _model_ref = "model-retry"

    def __init__(self, broker: _RetryBroker) -> None:
        self.broker = broker
        self._decision: dict[str, object] | None = None
        self.calls = 0

    async def on_bar(self, tm: dt.datetime) -> None:
        self.calls += 1
        if self.calls == 1:
            self._decision = {
                "signal_date": tm.date().isoformat(),
                "status": AWAITING_DATA,
                "candidates": [],
                "targets": [],
                "error": "实盘行情缺失",
            }
            return
        self._decision = {
            "signal_date": tm.date().isoformat(),
            "status": READY,
            "candidates": [
                {"rank": 1, "asset": "600001.SH", "name": "甲", "ml_score": 1.0}
            ],
            "targets": ["600001.SH"],
            "data_cutoff": tm.date().isoformat(),
        }
        self.broker.trades = [self.broker._retry_fill]
        self.broker.asset = SimpleNamespace(total=9990.0, cash=8990.0, market_value=1000.0)


@pytest.fixture
def tracking(tmp_path) -> TrackingStore:
    return TrackingStore(tmp_path / "retry.db")


def _session(tracking: TrackingStore, strategy: _RetryStrategy) -> StrategySession:
    manager = SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime_specs={},
        _latest_completed_30m_bar=lambda now: COMPLETED,
        process_next_open_30m_intents=None,
        _save_specs=lambda: None,
    )
    return StrategySession(
        manager,
        SimpleNamespace(runtime_id="paper:p1", portfolio_id="p1", strategy_id="s1"),
        strategy,
        [],
        strategy.broker,
        "30m",
        "close",
        (None, None),
    )


def _tick(session: StrategySession) -> None:
    asyncio.run(session._minute_signal(COMPLETED + dt.timedelta(minutes=30)))


def test_waiting_slot_does_not_advance_the_session_cursor(tracking) -> None:
    strategy = _RetryStrategy(_RetryBroker())
    session = _session(tracking, strategy)

    _tick(session)

    assert strategy.calls == 1
    assert session.last_bar is None
    signal = store_for(tracking.path).get(
        "paper:p1", source=ACTUAL, slot=SLOT, bar_interval="30m"
    )
    assert signal is not None and signal.status == AWAITING_DATA


def test_retry_records_the_fill_produced_by_the_successful_attempt(tracking) -> None:
    """The retried slot's trade must appear in the actual ledger."""
    strategy = _RetryStrategy(_RetryBroker())
    session = _session(tracking, strategy)

    _tick(session)
    _tick(session)

    assert strategy.calls == 2
    assert session.last_bar == COMPLETED
    signal = store_for(tracking.path).get(
        "paper:p1", source=ACTUAL, slot=SLOT, bar_interval="30m"
    )
    assert signal is not None and signal.status == READY
    bars = tracking.list_bars("paper:p1", source="actual")
    assert [bar["bar_slot"] for bar in bars] == [SLOT]
    trade_ids = [trade["tid"] for bar in bars for trade in bar["trades"]]
    assert trade_ids == ["retry-fill-1"]
    assert bars[0]["cash"] == pytest.approx(8990.0)
