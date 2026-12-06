"""Side-signal capture around the actual ``on_bar`` call.

These pin the deployment-blocking contract:

* an exception raised by ``on_bar`` is recorded for the known closed slot and
  then propagates unchanged, so matching/bookkeeping semantics are untouched;
* a decision the strategy published before the failure is kept - one failed
  order is not a failed selection;
* a diagnostic store error (lookup, initialisation or write) never escapes,
  never replaces the strategy's own exception, and never lets an already
  confirmed slot run twice.

All coordination is event-driven; there are no sleeps and no reruns.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from types import SimpleNamespace

import pytest

from quantide.service import strategy_session
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    FAILED,
    READY,
    StrategySignalStore,
    store_for,
)
from quantide.service.strategy_tracking import TrackingStore

SLOT = "2026-11-20"
NOW = dt.datetime(2026, 11, 20, 14, 57)


def _runtime() -> SimpleNamespace:
    return SimpleNamespace(runtime_id="paper:p1", portfolio_id="p1", strategy_id="s1")


class _Broker:
    def __init__(self) -> None:
        self.positions: dict[str, object] = {}


class _Proxy:
    """Minimal queued-dispatch broker proxy: the session swaps it in for on_bar."""

    def __init__(self, broker, **kwargs) -> None:
        self.broker = broker
        self.boundary = kwargs


class _FlakyStrategy:
    """Publishes a decision, then optionally raises from the same call."""

    _model_engine = "LightGBM"
    _model_ref = "model-1"

    def __init__(self, *, decision=None, raises=None) -> None:
        self.broker: object | None = None  # ``_dispatch`` swaps in the proxy
        self._decision = decision
        self._raises = raises
        self.calls = 0

    async def on_bar(self, tm: dt.datetime) -> None:
        self.calls += 1
        if self._raises is not None:
            raise self._raises


@pytest.fixture
def tracking(tmp_path) -> TrackingStore:
    return TrackingStore(tmp_path / "app.db")


def _session(tracking: TrackingStore, strategy) -> StrategySession:
    """Build a queued 1d session whose ``on_bar`` runs through the dispatch proxy.

    The non-queued path calls ``on_bar`` directly; the queued path is the one the
    deployment report covers, so the exception must be captured there too.
    """
    manager = SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime_specs={},
        _next_open_decision_day=lambda now: dt.date(2026, 11, 20),
        _save_specs=lambda: None,
    )
    return StrategySession(
        manager,
        _runtime(),
        strategy,
        [],
        _Broker(),
        "1d",
        "next_open",
        (_Proxy, None),
    )


def _minute_session(tracking: TrackingStore, strategy, completed: dt.datetime) -> StrategySession:
    """Build a closed-bar 30m session that dispatches ``on_bar`` directly."""
    manager = SimpleNamespace(
        tracking_store=tracking,
        _lock=threading.RLock(),
        _runtime_specs={},
        _latest_completed_30m_bar=lambda now: completed,
        process_next_open_30m_intents=None,
        _save_specs=lambda: None,
    )
    return StrategySession(
        manager,
        _runtime(),
        strategy,
        [],
        _Broker(),
        "30m",
        "close",
        (None, None),
    )


def _decision(status=READY, *, candidates=None, signal_date=SLOT) -> dict:
    rows = candidates if candidates is not None else [{"rank": 1, "asset": "600001.SH"}]
    return {
        "signal_date": signal_date,
        "status": status,
        "candidates": list(rows),
        "targets": [item["asset"] for item in rows],
        "data_cutoff": signal_date,
        "engine": "LightGBM",
        "model_ref": "model-1",
    }


def test_on_bar_exception_is_recorded_and_propagates(tracking, monkeypatch) -> None:
    """A failing ``on_bar`` records ``failed`` for the known slot, then re-raises."""
    monkeypatch.setattr(strategy_session, "store_for", store_for)
    boom = RuntimeError("order rejected")
    strategy = _FlakyStrategy(raises=boom)
    session = _session(tracking, strategy)

    with pytest.raises(RuntimeError) as caught:
        asyncio.run(session._daily_signal(NOW))

    assert caught.value is boom
    signal = store_for(tracking.path).get("paper:p1", source=ACTUAL, slot=SLOT)
    assert signal is not None
    assert signal.status == FAILED
    assert "order rejected" in signal.error


def test_published_decision_survives_a_later_order_failure(tracking, monkeypatch) -> None:
    """A published selection is kept: an order failure is not a selection failure."""
    monkeypatch.setattr(strategy_session, "store_for", store_for)
    strategy = _FlakyStrategy(
        decision=_decision(candidates=[{"rank": 1, "asset": "600001.SH"}]),
        raises=RuntimeError("broker timeout"),
    )
    session = _session(tracking, strategy)

    with pytest.raises(RuntimeError):
        asyncio.run(session._daily_signal(NOW))

    signal = store_for(tracking.path).get("paper:p1", source=ACTUAL, slot=SLOT)
    assert signal is not None
    assert signal.status == READY
    assert signal.candidates[0]["asset"] == "600001.SH"
    assert signal.error == ""


def test_store_lookup_failure_cannot_mask_the_strategy_exception(tracking, monkeypatch) -> None:
    """A diagnostic store error must not replace the caller's own exception."""

    def broken(_path):
        raise OSError("database is locked")

    monkeypatch.setattr(strategy_session, "store_for", broken)
    boom = ValueError("strategy bug")
    session = _session(tracking, _FlakyStrategy(raises=boom))

    with pytest.raises(ValueError) as caught:
        asyncio.run(session._daily_signal(NOW))

    assert caught.value is boom


def test_store_lookup_failure_does_not_block_a_confirmed_slot(tracking, monkeypatch) -> None:
    """An unreadable signal store must not change the confirmed-slot guard."""

    class _CountingStore(StrategySignalStore):
        reads = 0

        def get(self, *args, **kwargs):
            _CountingStore.reads += 1
            return super().get(*args, **kwargs)

    store = _CountingStore(tracking.path)
    store.record(
        runtime_id="paper:p1",
        portfolio_id="p1",
        source=ACTUAL,
        slot="2026-11-20T10:00:00+08:00",
        signal_date="2026-11-20",
        status=READY,
        bar_interval="30m",
        candidates=[{"rank": 1, "asset": "600001.SH"}],
    )

    def broken(_path):
        raise OSError("database is locked")

    monkeypatch.setattr(strategy_session, "store_for", lambda _path: store)
    session = _minute_session(tracking, _FlakyStrategy(), dt.datetime(2026, 11, 20, 10, 30))
    session.interval = "30m"

    completed = dt.datetime(2026, 11, 20, 10, 0)
    # The bar snapshot exists, so the slot is confirmed: the retryable probe is
    # answered by the stored signal, and the strategy is not run a second time.
    tracking.save_bar(
        runtime_id="paper:p1",
        portfolio_id="p1",
        bar_slot="2026-11-20T10:00:00+08:00",
        bar_interval="30m",
        source="actual",
        nav=1.0,
        cash=1.0,
        market_value=0.0,
        positions=[],
        trades=[],
        model_hash="",
        model_ref="",
        write_once=True,
    )
    assert session._signal_already_processed(completed) is True
    assert _CountingStore.reads == 1

    monkeypatch.setattr(strategy_session, "store_for", broken)
    # Unknown state stays "already processed": a diagnostic failure never
    # re-runs a slot that already produced its factual bar.
    assert session._signal_already_processed(completed) is True


def test_retryable_slot_is_retried_after_a_store_error(tracking, monkeypatch) -> None:
    """When the guard cannot confirm a slot, an unfinished record is still retried."""
    store_for(tracking.path).record(
        runtime_id="paper:p1",
        portfolio_id="p1",
        source=ACTUAL,
        slot=SLOT,
        signal_date=SLOT,
        status=AWAITING_DATA,
        candidates=[],
        targets=[],
    )
    session = _session(tracking, _FlakyStrategy())

    assert session._signal_retryable(SLOT) is True

    def broken(_path):
        raise OSError("database is locked")

    monkeypatch.setattr(strategy_session, "store_for", broken)
    # Unknown state is treated as "not confirmed retryable": the caller's bar
    # guard still decides, and no diagnostic error escapes.
    assert session._signal_retryable(SLOT) is False


def test_store_write_failure_is_swallowed(tracking, monkeypatch) -> None:
    """A failed diagnostic write never escapes into the trading path."""

    class _BrokenStore(StrategySignalStore):
        def record(self, *args, **kwargs):
            raise OSError("disk full")

    monkeypatch.setattr(strategy_session, "store_for", lambda _path: _BrokenStore(tracking.path))
    session = _session(tracking, _FlakyStrategy(decision=_decision()))

    session._record_actual_signal(slot=SLOT, signal_date=SLOT)

    assert store_for(tracking.path).get("paper:p1", source=ACTUAL, slot=SLOT) is None


def test_minute_on_bar_exception_is_recorded_for_the_completed_bar(tracking) -> None:
    """A real ``on_bar`` failure on a 30m bar leaves a ``failed`` signal for it."""
    completed = dt.datetime(2026, 11, 20, 14, 30)
    boom = RuntimeError("bar order rejected")
    strategy = _FlakyStrategy(raises=boom)
    session = _minute_session(tracking, strategy, completed)

    with pytest.raises(RuntimeError) as caught:
        asyncio.run(session._minute_signal(completed + dt.timedelta(minutes=30)))

    assert caught.value is boom
    assert strategy.calls == 1
    signal = store_for(tracking.path).get(
        "paper:p1", source=ACTUAL, slot="2026-11-20T14:30:00+08:00", bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == FAILED
    assert "bar order rejected" in signal.error
    # The failed bar must not be marked as the last processed one, so the next
    # tick retries it and a successful run can upgrade the record.
    assert session.last_bar is None


def test_minute_bar_keeps_a_published_decision_when_a_later_step_fails(tracking) -> None:
    """Order failure is not selection failure on the 30m path either."""
    completed = dt.datetime(2026, 11, 20, 14, 30)
    strategy = _FlakyStrategy(raises=RuntimeError("broker timeout"))
    session = _minute_session(tracking, strategy, completed)

    strategy._decision = _decision(signal_date=completed.date().isoformat())
    with pytest.raises(RuntimeError):
        asyncio.run(session._minute_signal(completed + dt.timedelta(minutes=30)))

    signal = store_for(tracking.path).get(
        "paper:p1", source=ACTUAL, slot="2026-11-20T14:30:00+08:00", bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == READY
    assert signal.candidates[0]["asset"] == "600001.SH"


def test_other_slot_decision_is_never_filed_into_this_slot(tracking) -> None:
    """A decision for another date is never written, but the failure still is."""
    strategy = _FlakyStrategy(
        decision=_decision(signal_date="2026-11-19"), raises=RuntimeError("boom")
    )
    session = _minute_session(tracking, strategy, dt.datetime(2026, 11, 20, 14, 30))

    with pytest.raises(RuntimeError):
        asyncio.run(session._minute_signal(dt.datetime(2026, 11, 20, 15, 0)))

    store = store_for(tracking.path)
    assert store.get("paper:p1", source=ACTUAL, slot=SLOT, bar_interval="30m") is None
    signal = store.get(
        "paper:p1", source=ACTUAL, slot="2026-11-20T14:30:00+08:00", bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == FAILED
    assert signal.candidates == ()
