"""Signal capture at computation time for the actual and shadow instances.

These cover the wiring, not just the store: the shadow task and the live
session each write only their own ``source`` for the closed slot they actually
decided on, stale selections are never reused, a slot that was waiting for data
is upgraded by the retry that does decide, and a restart reads the records back
without recomputing anything.
"""

from __future__ import annotations

import datetime as dt
import threading
from types import SimpleNamespace

import pytest

from quantide.service import strategy_signals, strategy_tasks
from quantide.service.strategy_session import StrategySession
from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    EMPTY,
    FAILED,
    READY,
    SHADOW,
    store_for,
)
from quantide.service.strategy_tracking import TrackingStore


def _strategy(selection, signal_date: dt.date, *, status: str | None = None) -> SimpleNamespace:
    """Stand-in for ``on_bar`` publishing the decision this call computed."""
    if status is None:
        status = READY if selection else EMPTY
    return SimpleNamespace(
        _model_engine="LightGBM",
        _model_ref="model-42",
        _decision={
            "signal_date": signal_date.isoformat(),
            "status": status,
            "candidates": list(selection),
            "targets": [item["asset"] for item in selection],
            "data_cutoff": signal_date.isoformat(),
            "engine": "LightGBM",
            "model_ref": "model-42",
        },
    )


def _runtime() -> SimpleNamespace:
    return SimpleNamespace(runtime_id="paper:p1", portfolio_id="p1", strategy_id="s1")


@pytest.fixture
def tracking(tmp_path, monkeypatch) -> TrackingStore:
    store = TrackingStore(tmp_path / "app.db")
    monkeypatch.setattr(strategy_tasks, "tracking_store", store)
    return store


def _signals(tracking: TrackingStore):
    return store_for(tracking.path)


def _session(tracking: TrackingStore, strategy: SimpleNamespace) -> StrategySession:
    manager = SimpleNamespace(tracking_store=tracking, _lock=threading.RLock(), _runtime_specs={})
    return StrategySession(
        manager,
        _runtime(),
        strategy,
        [],
        SimpleNamespace(positions={}),
        "1d",
        "close",
        (None, None),
    )


def test_shadow_task_records_only_the_shadow_source(tracking) -> None:
    strategy = _strategy(
        [{"rank": 1, "asset": "600001.SH", "ml_score": 0.5}], dt.date(2026, 11, 20)
    )

    strategy_tasks._record_signal(
        _runtime(), strategy, dt.date(2026, 11, 20), source=SHADOW, interval="1d"
    )

    shadow = _signals(tracking).get("paper:p1", source=SHADOW, slot="2026-11-20")
    assert shadow is not None
    assert shadow.status == READY
    assert shadow.candidates[0]["asset"] == "600001.SH"
    assert shadow.engine == "LightGBM"
    assert _signals(tracking).get("paper:p1", source=ACTUAL, slot="2026-11-20") is None


def test_shadow_failure_keeps_the_error_and_no_candidates(tracking) -> None:
    strategy_tasks._record_signal(
        _runtime(), None, dt.date(2026, 11, 20), source=SHADOW, interval="1d", error="行情缺失"
    )

    shadow = _signals(tracking).get("paper:p1", source=SHADOW, slot="2026-11-20")
    assert shadow is not None
    assert shadow.status == FAILED
    assert shadow.error == "行情缺失"
    assert shadow.candidates == ()


def test_actual_and_shadow_share_a_slot_without_cross_writing(tracking) -> None:
    actual_strategy = _strategy([{"rank": 1, "asset": "600001.SH"}], dt.date(2026, 11, 20))
    shadow_strategy = _strategy([{"rank": 1, "asset": "300001.SZ"}], dt.date(2026, 11, 20))

    session = _session(tracking, actual_strategy)
    session._record_actual_signal(slot="2026-11-20", signal_date="2026-11-20")
    strategy_tasks._record_signal(
        _runtime(), shadow_strategy, dt.date(2026, 11, 20), source=SHADOW, interval="1d"
    )

    both = _signals(tracking).list_for_slot("paper:p1", slot="2026-11-20")
    assert set(both) == {ACTUAL, SHADOW}
    assert both[ACTUAL].candidates[0]["asset"] == "600001.SH"
    assert both[SHADOW].candidates[0]["asset"] == "300001.SZ"


def test_repeated_actual_tick_does_not_rewrite_a_finished_slot(tracking) -> None:
    strategy = _strategy([{"rank": 1, "asset": "600001.SH"}], dt.date(2026, 11, 20))
    session = _session(tracking, strategy)

    session._record_actual_signal(signal_date="2026-11-20")
    # A second call for the same finished slot may publish something else, but
    # the completed record must not be overwritten.
    strategy._decision["candidates"] = [{"rank": 1, "asset": "000002.SZ"}]
    strategy._decision["targets"] = ["000002.SZ"]
    session._record_actual_signal(signal_date="2026-11-20")

    signal = _signals(tracking).get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.candidates[0]["asset"] == "600001.SH"


def test_waiting_slot_is_upgraded_by_the_successful_retry(tracking) -> None:
    """``awaiting_data`` is retryable; the later ready decision must replace it."""
    waiting = _strategy([], dt.date(2026, 11, 20), status=AWAITING_DATA)
    strategy_tasks._record_signal(
        _runtime(), waiting, dt.date(2026, 11, 20), source=ACTUAL, interval="1d"
    )
    first = _signals(tracking).get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert first is not None and first.status == AWAITING_DATA

    ready = _strategy([{"rank": 1, "asset": "600001.SH"}], dt.date(2026, 11, 20))
    strategy_tasks._record_signal(
        _runtime(), ready, dt.date(2026, 11, 20), source=ACTUAL, interval="1d"
    )

    upgraded = _signals(tracking).get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert upgraded is not None
    assert upgraded.status == READY
    assert upgraded.candidates[0]["asset"] == "600001.SH"


def test_failed_slot_is_upgraded_by_the_successful_retry(tracking) -> None:
    strategy_tasks._record_signal(
        _runtime(), None, dt.date(2026, 11, 20), source=SHADOW, interval="1d", error="boom"
    )
    assert _signals(tracking).get("paper:p1", source=SHADOW, slot="2026-11-20").status == FAILED

    ready = _strategy([{"rank": 1, "asset": "300001.SZ"}], dt.date(2026, 11, 20))
    strategy_tasks._record_signal(
        _runtime(), ready, dt.date(2026, 11, 20), source=SHADOW, interval="1d"
    )

    upgraded = _signals(tracking).get("paper:p1", source=SHADOW, slot="2026-11-20")
    assert upgraded is not None
    assert upgraded.status == READY
    assert upgraded.candidates[0]["asset"] == "300001.SZ"


def test_finished_slot_is_never_downgraded_by_a_later_failure(tracking) -> None:
    ready = _strategy([{"rank": 1, "asset": "600001.SH"}], dt.date(2026, 11, 20))
    strategy_tasks._record_signal(
        _runtime(), ready, dt.date(2026, 11, 20), source=ACTUAL, interval="1d"
    )
    strategy_tasks._record_signal(
        _runtime(), None, dt.date(2026, 11, 20), source=ACTUAL, interval="1d", error="boom"
    )

    signal = _signals(tracking).get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.status == READY
    assert signal.error == ""


def test_a_strategy_that_publishes_nothing_writes_nothing(tracking) -> None:
    """A 30m smoke strategy has no ranked selection, so it must not write EMPTY rows."""
    plain = SimpleNamespace()  # no ``_decision`` at all

    strategy_tasks._record_signal(
        _runtime(), plain, dt.date(2026, 11, 20), source=SHADOW, interval="1d"
    )

    assert _signals(tracking).recent("paper:p1", source=SHADOW) == []


def test_old_in_memory_selection_is_not_reused_after_restart(tracking) -> None:
    """A restarted engine has no live decision; an old ``_last_selection`` must not leak."""
    stale = SimpleNamespace(_last_selection=[{"rank": 1, "asset": "600001.SH"}])
    stale._last_selection_signal_date = dt.date(2026, 11, 19)

    strategy_tasks._record_signal(
        _runtime(), stale, dt.date(2026, 11, 20), source=SHADOW, interval="1d"
    )

    assert _signals(tracking).recent("paper:p1", source=SHADOW) == []


def test_restart_reads_the_persisted_slot(tracking) -> None:
    strategy = _strategy([{"rank": 1, "asset": "600001.SH"}], dt.date(2026, 11, 20))
    strategy_tasks._record_signal(
        _runtime(), strategy, dt.date(2026, 11, 20), source=SHADOW, interval="1d"
    )

    # Simulate a restart: drop the cached stores and reopen from disk.
    strategy_signals._STORES.clear()
    reopened = store_for(tracking.path)

    signal = reopened.get("paper:p1", source=SHADOW, slot="2026-11-20")
    assert signal is not None
    assert signal.candidates[0]["asset"] == "600001.SH"
