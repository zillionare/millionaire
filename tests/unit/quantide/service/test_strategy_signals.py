"""Durable actual/shadow stock-selection signals.

Covers the contract the UI depends on: distinct statuses, a finished slot that
is never rewritten, a retryable slot that a later success may upgrade, strict
actual/shadow independence, restart read-back - and the fact that importing the
module never creates the application database.
"""

from __future__ import annotations

import datetime as dt

import pytest

from quantide.service.strategy_signals import (
    ACTUAL,
    AWAITING_DATA,
    EMPTY,
    FAILED,
    READY,
    SHADOW,
    StrategySignalStore,
    preferred_slot,
    record_decision,
    signal_key,
)


@pytest.fixture
def store(tmp_path) -> StrategySignalStore:
    return StrategySignalStore(tmp_path / "signals.db")


def _record(store: StrategySignalStore, **overrides) -> bool:
    payload = {
        "runtime_id": "paper:p1",
        "portfolio_id": "p1",
        "source": ACTUAL,
        "slot": "2026-11-20",
        "signal_date": "2026-11-20",
        "status": READY,
        "candidates": [{"rank": 1, "asset": "600001.SH", "ml_score": 1.5}],
        "targets": ["600001.SH"],
        "generated_at": "2026-11-20T14:57:00",
        "data_cutoff": "2026-11-20",
    }
    payload.update(overrides)
    return store.record(**payload)


def test_ready_signal_round_trips_with_ranking_and_timing(store) -> None:
    assert _record(store) is True

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")

    assert signal is not None
    assert signal.status == READY
    assert signal.generated_at == "2026-11-20T14:57:00"
    assert signal.data_cutoff == "2026-11-20"
    assert signal.candidates[0]["asset"] == "600001.SH"
    assert signal.targets == ("600001.SH",)


def test_repeated_writes_for_a_finished_slot_are_idempotent(store) -> None:
    """A repeated tick or a restart must not rewrite a completed slot."""
    assert _record(store) is True
    assert _record(store, candidates=[{"rank": 1, "asset": "000002.SZ"}]) is False

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.candidates[0]["asset"] == "600001.SH"


def test_awaiting_data_is_upgraded_by_a_ready_retry(store) -> None:
    assert _record(store, status=AWAITING_DATA, candidates=[], targets=[]) is True
    assert _record(store) is True

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.status == READY
    assert signal.candidates[0]["asset"] == "600001.SH"


def test_failed_is_upgraded_by_a_ready_retry(store) -> None:
    assert _record(store, status=FAILED, candidates=[], targets=[], error="boom") is True
    assert _record(store) is True

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.status == READY
    assert signal.error == ""


def test_finished_slot_is_not_downgraded_by_a_later_failure(store) -> None:
    assert _record(store) is True
    assert _record(store, status=FAILED, candidates=[], targets=[], error="boom") is False

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.status == READY
    assert signal.error == ""


def test_empty_is_final_and_not_overwritten(store) -> None:
    assert _record(store, status=EMPTY, candidates=[], targets=[]) is True
    assert _record(store) is False

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.status == EMPTY


def test_actual_and_shadow_instances_never_cross_write(store) -> None:
    _record(store, source=ACTUAL, candidates=[{"rank": 1, "asset": "600001.SH"}])
    _record(
        store,
        source=SHADOW,
        candidates=[{"rank": 1, "asset": "300001.SZ"}],
        generated_at="2026-11-20T15:05:00",
    )

    actual = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    shadow = store.get("paper:p1", source=SHADOW, slot="2026-11-20")

    assert actual is not None and shadow is not None
    assert actual.candidates[0]["asset"] == "600001.SH"
    assert shadow.candidates[0]["asset"] == "300001.SZ"
    assert actual.generated_at != shadow.generated_at


def test_statuses_distinguish_empty_awaiting_failed_and_absent(store) -> None:
    _record(store, source=ACTUAL, slot="2026-11-17", status=EMPTY, candidates=[], targets=[])
    _record(store, source=ACTUAL, slot="2026-11-18", status=AWAITING_DATA, candidates=[])
    _record(store, source=ACTUAL, slot="2026-11-19", status=FAILED, error="boom")

    statuses = {signal.slot: signal.status for signal in store.recent("paper:p1", source=ACTUAL)}

    assert statuses == {
        "2026-11-17": EMPTY,
        "2026-11-18": AWAITING_DATA,
        "2026-11-19": FAILED,
    }
    assert store.get("paper:p1", source=ACTUAL, slot="2026-11-16") is None


def test_same_slot_lookup_returns_both_instances(store) -> None:
    _record(store, source=ACTUAL)
    _record(store, source=SHADOW)

    both = store.list_for_slot("paper:p1", slot="2026-11-20")

    assert set(both) == {ACTUAL, SHADOW}


def test_restart_reads_back_persisted_slots(store, tmp_path) -> None:
    """A fresh store over the same database sees the earlier signals."""
    _record(store)

    reopened = StrategySignalStore(tmp_path / "signals.db")
    signal = reopened.get("paper:p1", source=ACTUAL, slot="2026-11-20")

    assert signal is not None
    assert signal.status == READY


def test_pending_slot_wins_over_an_older_success_cursor(store) -> None:
    """A slot waiting for data is current; an older success must not hide it."""
    _record(store, source=ACTUAL, slot="2026-11-19", signal_date="2026-11-19")
    _record(
        store,
        source=SHADOW,
        slot="2026-11-20",
        signal_date="2026-11-20",
        status=AWAITING_DATA,
        candidates=[],
        targets=[],
    )

    run = {"last_tracking_date": "2026-11-19"}
    assert preferred_slot(store, "p1", run=run) == "2026-11-20"


def test_constructing_a_store_does_not_create_the_database(tmp_path) -> None:
    path = tmp_path / "not-yet" / "signals.db"
    StrategySignalStore(path)

    assert not path.exists()


def test_reading_before_any_write_creates_nothing_and_returns_empty(tmp_path) -> None:
    path = tmp_path / "not-yet" / "signals.db"
    instance = StrategySignalStore(path)

    assert instance.recent("paper:p1", source=ACTUAL) == []
    assert instance.latest_slot("p1") is None
    assert not path.exists()


class _Strategy:
    """Minimal stand-in for a strategy's published per-call decision."""

    def __init__(self, *, selection, signal_date, status=None, data_cutoff="") -> None:
        if status is None:
            status = READY if selection else EMPTY
        self._decision = {
            "signal_date": signal_date.isoformat(),
            "status": status,
            "candidates": list(selection),
            "targets": [item["asset"] for item in selection],
            "data_cutoff": data_cutoff,
            "engine": "LightGBM",
            "model_ref": "model-1",
        }


def test_record_decision_uses_the_computed_selection(store) -> None:
    strategy = _Strategy(
        selection=[{"rank": 1, "asset": "600001.SH", "ml_score": 0.7}],
        signal_date=dt.date(2026, 11, 20),
        data_cutoff="2026-11-20",
    )

    assert record_decision(
        strategy,
        runtime_id="paper:p1",
        portfolio_id="p1",
        source=SHADOW,
        slot="2026-11-20",
        store=store,
    )

    signal = store.get("paper:p1", source=SHADOW, slot="2026-11-20")
    assert signal is not None
    assert signal.status == READY
    assert signal.signal_date == "2026-11-20"
    assert signal.targets == ("600001.SH",)
    assert signal.engine == "LightGBM"


def test_record_decision_keeps_unknown_data_cutoff_empty(store) -> None:
    """An unknown data cutoff must stay empty, not be faked from the trade date."""
    strategy = _Strategy(
        selection=[{"rank": 1, "asset": "600001.SH"}], signal_date=dt.date(2026, 11, 20)
    )

    record_decision(
        strategy,
        runtime_id="paper:p1",
        portfolio_id="p1",
        source=ACTUAL,
        slot="2026-11-20",
        store=store,
    )

    signal = store.get("paper:p1", source=ACTUAL, slot="2026-11-20")
    assert signal is not None
    assert signal.data_cutoff == ""


def test_record_decision_ignores_a_strategy_without_a_current_decision(store) -> None:
    """An engine that published nothing must not inherit an earlier ranking."""
    stale = type("Stale", (), {"_last_selection": [{"rank": 1, "asset": "600001.SH"}]})()

    assert (
        record_decision(
            stale,
            runtime_id="paper:p1",
            portfolio_id="p1",
            source=ACTUAL,
            slot="2026-11-20",
            store=store,
        )
        is False
    )
    assert store.recent("paper:p1", source=ACTUAL) == []


def test_record_decision_rejects_an_unknown_status(store) -> None:
    strategy = _Strategy(selection=[], signal_date=dt.date(2026, 11, 20), status="whatever")

    assert (
        record_decision(
            strategy,
            runtime_id="paper:p1",
            portfolio_id="p1",
            source=ACTUAL,
            slot="2026-11-20",
            store=store,
        )
        is False
    )


def test_signal_key_is_stable_and_source_scoped() -> None:
    actual = signal_key("paper:p1", ACTUAL, "2026-11-20")
    shadow = signal_key("paper:p1", SHADOW, "2026-11-20")

    assert actual != shadow
    assert actual == signal_key("paper:p1", ACTUAL, "2026-11-20")
