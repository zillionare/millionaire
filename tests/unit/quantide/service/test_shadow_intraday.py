"""Closed-bar 30m Shadow-Run replay, gaps, T+1 and restart idempotency."""

from __future__ import annotations

import datetime
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from quantide.service.shadow_intraday import IntradayShadowRunner, load_closed_bar_frame
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text


def _slot(day: int, hour: int, minute: int) -> datetime.datetime:
    return datetime.datetime(2026, 10, day, hour, minute)


def _frame(slot: datetime.datetime, price: float = 10.0) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [slot],
            "asset": ["000001.SZ"],
            "open": [price],
            "high": [price + 0.1],
            "low": [price - 0.1],
            "close": [price],
            "volume": [100000.0],
            "amount": [1_000_000.0],
            "is_st": [False],
            "up_limit": [price * 1.1],
            "down_limit": [price * 0.9],
        }
    )


def _runtime():
    return SimpleNamespace(
        runtime_id="paper:p1",
        portfolio_id="p1",
        strategy_name="Dummy30m",
        strategy_id="s1",
        mode="paper",
        status="running",
        interval="30m",
        symbols=["000001.SZ"],
        config={"fill_timing": "next_open", "slippage_pct": 0.0},
        principal=100000.0,
        broker=None,
    )


def test_load_closed_bar_frame_ignores_forming_bucket():
    target = _slot(27, 10, 30)

    class _Minutes:
        @staticmethod
        def get_bars_in_range(start, end=None, assets=None, adjust=None, eager_mode=True):
            return pl.concat(
                [
                    _frame(_slot(27, 10, 0)),
                    _frame(target),
                    _frame(target + datetime.timedelta(minutes=30)),
                ]
            )

    frame = load_closed_bar_frame(target, ["000001.SZ"], minute_model=_Minutes())
    assert frame is not None
    assert frame["date"].to_list() == [target]


def test_30m_ledger_replays_full_day_t1_gap_and_restart(tmp_path, monkeypatch):
    store = TrackingStore(tmp_path / "shadow-30m.db")
    slot = _slot(27, 10, 0)
    store.ensure_run(
        "paper:p1",
        "p1",
        start_date=slot.date(),
        fill_timing="next_open",
        bar_interval="30m",
    )
    store.save_shadow_state("paper:p1", "p1", cash=100000, positions=[])

    slots = [
        _slot(27, 10, 0),
        _slot(27, 10, 30),
        _slot(27, 11, 0),
        _slot(27, 11, 30),
        _slot(27, 13, 30),
        _slot(27, 14, 0),
        _slot(27, 14, 30),
        _slot(27, 15, 0),
        _slot(28, 10, 0),
        _slot(28, 10, 30),
        _slot(28, 11, 0),
        _slot(28, 11, 30),
        _slot(28, 13, 30),
        _slot(28, 14, 0),
        _slot(28, 14, 30),
        _slot(28, 15, 0),
    ]
    frames = {item: _frame(item, 10.0 + index * 0.1) for index, item in enumerate(slots)}
    import quantide.service.shadow_intraday as shadow_module

    next_by_slot = dict(zip(slots, slots[1:], strict=False))
    monkeypatch.setattr(shadow_module.calendar, "is_trade_day", lambda _: True)
    monkeypatch.setattr(shadow_module.calendar, "floor", lambda now, _: now)
    monkeypatch.setattr(shadow_module.calendar, "shift", lambda item, *_: next_by_slot[item])
    runner = IntradayShadowRunner(store)
    runner.frame = lambda item, runtime: frames.get(item)  # type: ignore[method-assign]

    class _Strategy:
        def __init__(self, broker, config):
            self.broker = broker
            self.config = config
            self._decision = None

        async def init(self):
            return None

        async def on_bar(self, bar):
            self._decision = None
            if bar == _slot(27, 14, 30):
                self._decision = {
                    "signal_date": bar.date().isoformat(),
                    "status": "ready",
                    "candidates": [{"rank": 1, "asset": "000001.SZ"}],
                    "targets": ["000001.SZ"],
                    "data_cutoff": bar.isoformat(),
                }
                await self.broker.buy_amount("000001.SZ", 10000)
            if bar == _slot(28, 10, 0):
                await self.broker.sell("000001.SZ", 100)

    class _Loader:
        @staticmethod
        def load_from_cache():
            return {"Dummy30m": _Strategy}

    monkeypatch.setattr("quantide.service.discovery.strategy_loader", _Loader())
    runtime = _runtime()

    for item in slots[:8]:
        assert runner.run(runtime, item) == 1
    run = store.get_run("paper:p1")
    assert run is not None and run["last_tracking_slot"] == bar_slot_text(_slot(27, 15, 0))
    bars = store.list_bars("paper:p1", "p1", bar_interval="30m")
    assert len(bars) == 8
    assert bars[-1]["trades"], "14:30 next_open intent should fill at 15:00"

    del frames[_slot(28, 11, 0)]
    reference = "quantide.service.session_factors.daily_bars.get_close_adjust_factor"
    monkeypatch.setattr(reference, lambda *a: pl.DataFrame())
    assert runner.run(runtime, slots[8]) == 0
    assert store.get_run("paper:p1")["last_tracking_slot"] == bar_slot_text(slots[7])
    proof = pl.DataFrame(
        {
            "date": [slots[7].date(), slots[8].date()],
            "asset": ["000001.SZ"] * 2,
            "adjust": [1.0] * 2,
        }
    )
    monkeypatch.setattr(reference, lambda *a: proof)
    assert runner.run(runtime, _slot(28, 10, 0)) == 1
    assert runner.run(runtime, _slot(28, 10, 30)) == 1
    assert runner.run(runtime, _slot(28, 11, 30)) == 0
    run = store.get_run("paper:p1")
    assert run is not None
    assert run["gap_slots"] == [bar_slot_text(_slot(28, 11, 0))]
    assert run["last_tracking_slot"] == bar_slot_text(_slot(28, 10, 30))
    day2 = [
        bar
        for bar in store.list_bars("paper:p1", "p1", bar_interval="30m")
        if str(bar["bar_slot"]).startswith("2026-10-28")
    ]
    assert len(day2) == 2
    assert day2[0]["positions"][0]["avail"] == day2[0]["positions"][0]["shares"]
    assert day2[0]["positions"][0]["avail"] > 0, "T+1 shares should unlock at day 2 open"
    assert day2[1]["trades"], "10:00 sell intent should fill at the next closed slot"
    assert day2[1]["positions"][0]["shares"] < day2[0]["positions"][0]["shares"]

    frames[_slot(28, 11, 0)] = _frame(_slot(28, 11, 0))
    assert runner.run(runtime, _slot(28, 13, 30)) == 3
    run = store.get_run("paper:p1")
    assert run is not None
    assert run["gap_slots"] == []
    assert run["last_tracking_slot"] == bar_slot_text(_slot(28, 13, 30))
    assert runner.run(runtime, _slot(28, 13, 30)) == 0

    day2 = [
        bar
        for bar in store.list_bars("paper:p1", "p1", bar_interval="30m")
        if str(bar["bar_slot"]).startswith("2026-10-28")
    ]
    assert len(day2) == 5
    assert len({bar["bar_slot"] for bar in day2}) == 5

    # Each replayed closed slot also carries the shadow instance's own signal.
    from quantide.service.strategy_signals import SHADOW, store_for

    recorded = {
        signal.slot
        for signal in store_for(store.path).recent(
            "paper:p1", source=SHADOW, bar_interval="30m", limit=50
        )
    }
    assert {bar_slot_text(item) for item in slots[:8]} <= recorded
    assert all(
        signal.source == SHADOW
        for signal in store_for(store.path).recent(
            "paper:p1", source=SHADOW, bar_interval="30m", limit=5
        )
    )


def test_latest_closed_session_slot_falls_back_to_closed_session(monkeypatch):
    from quantide.service.shadow_intraday import latest_closed_session_slot
    from quantide.service.strategy_runtime import StrategyRuntimeManager

    monkeypatch.setattr(
        StrategyRuntimeManager,
        "_latest_completed_30m_bar",
        staticmethod(lambda now: now),
    )
    assert latest_closed_session_slot(_slot(27, 10, 0)) == _slot(27, 10, 0)
    from quantide.service.shadow_intraday import SESSION_SLOT_TIMES

    for now in (_slot(27, 13, 0), _slot(27, 15, 30)):
        closed = latest_closed_session_slot(now)
        assert closed is None or (closed <= now and closed.time() in SESSION_SLOT_TIMES)


def test_first_slot_at_or_after_keeps_exact_enable_boundary(monkeypatch):
    from quantide.service import shadow_intraday as module

    monkeypatch.setattr(module.calendar, "is_trade_day", lambda _: True)
    assert module.first_slot_at_or_after(_slot(27, 10, 15)) == _slot(27, 10, 30)
    assert module.first_slot_at_or_after(_slot(27, 9, 0)) == _slot(27, 10, 0)


def test_shadow_actual_bar_uses_persisted_fact_not_current_broker(tmp_path, monkeypatch):
    store = TrackingStore(tmp_path / "shadow-actual.db")
    slot = _slot(27, 10, 0)
    store.ensure_run(
        "paper:p1", "p1", start_date=slot.date(), bar_interval="30m", start_slot=bar_slot_text(slot)
    )
    store.save_bar(
        runtime_id="paper:p1",
        portfolio_id="p1",
        bar_slot=bar_slot_text(slot),
        bar_interval="30m",
        source="actual",
        nav=8000.0,
        cash=8000.0,
        market_value=0.0,
        positions=[],
        trades=[{"asset": "000001.SZ", "amount": 100.0}],
        model_hash="old-model",
    )
    runtime = _runtime()
    runtime.broker = SimpleNamespace(
        asset=SimpleNamespace(total=9000.0, cash=9000.0, market_value=0.0), positions={}
    )
    runner = IntradayShadowRunner(store)
    runner.frame = lambda item, runtime: _frame(item)  # type: ignore[method-assign]
    calls = []

    def _replay(self, runtime, bar_slot, frame):
        calls.append(bar_slot)
        return {
            "dry_run": {
                "source": "dry_run",
                "nav": 10000.0,
                "cash": 10000.0,
                "market_value": 0.0,
                "positions": [],
                "trades": [],
                "model_hash": "",
            },
            "shadow_state": {"cash": 10000.0, "positions": []},
            "processed_intent_ids": [],
        }

    monkeypatch.setattr(IntradayShadowRunner, "_replay", _replay)
    monkeypatch.setattr(
        "quantide.service.shadow_intraday.latest_closed_session_slot", lambda now=None: slot
    )
    monkeypatch.setattr(
        "quantide.service.shadow_intraday.next_session_slot",
        lambda item: item + datetime.timedelta(minutes=30),
    )

    assert runner.run(runtime) == 1
    actual = store.get_bar("paper:p1", bar_slot_text(slot), source="actual")
    assert actual is not None
    assert actual["cash"] == 8000.0
    assert actual["model_hash"] == "old-model"


def test_real_subprocess_kill_after_committed_bar_resumes_without_duplicate(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    import textwrap

    root = tmp_path / "crash"
    root.mkdir()
    database = root / "shadow.db"
    marker = root / "killed.marker"
    script = root / "child.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import datetime, os, signal
            import polars as pl
            from types import SimpleNamespace
            from quantide.service.shadow_intraday import IntradayShadowRunner
            from quantide.service.strategy_tracking import TrackingStore, bar_slot_text

            slot = datetime.datetime(2026, 10, 27, 10, 0)
            end = datetime.datetime(2026, 10, 27, 10, 30)
            store = TrackingStore(r\"{database}\")
            store.ensure_run("paper:crash", "crash", start_date=slot.date(), bar_interval="30m", start_slot=bar_slot_text(slot))
            runtime = SimpleNamespace(runtime_id="paper:crash", portfolio_id="crash", interval="30m", config={{}}, principal=10000.0)

            class Runner(IntradayShadowRunner):
                def frame(self, item, runtime):
                    return pl.DataFrame({{"asset": ["A"], "close": [10.0]}})
                def _replay(self, runtime, item, frame):
                    if item == end and not os.path.exists(r\"{marker}\"):
                        open(r\"{marker}\", "w").close()
                        os.kill(os.getpid(), signal.SIGKILL)
                    return {{"dry_run": {{"source": "dry_run", "nav": 10000.0, "cash": 10000.0, "market_value": 0.0, "positions": [], "trades": [], "model_hash": ""}}, "shadow_state": {{"cash": 10000.0, "positions": []}}, "processed_intent_ids": []}}

            import quantide.service.shadow_intraday as module
            module.latest_closed_session_slot = lambda now=None: end
            module.next_session_slot = lambda item: item + datetime.timedelta(minutes=30)
            Runner(store).run(runtime)
            """
        ),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=Path(__file__).parents[4],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0
    assert marker.exists()
    store = TrackingStore(database)
    first = store.get_bar("paper:crash", bar_slot_text(_slot(27, 10, 0)), source="dry_run")
    assert first is not None
    assert store.get_run("paper:crash")["last_tracking_slot"] == bar_slot_text(_slot(27, 10, 0))

    class Runner(IntradayShadowRunner):
        def frame(self, item, runtime):
            return pl.DataFrame({"asset": ["A"], "close": [10.0]})

        def _replay(self, runtime, item, frame):
            return {
                "dry_run": {
                    "source": "dry_run",
                    "nav": 10000.0,
                    "cash": 10000.0,
                    "market_value": 0.0,
                    "positions": [],
                    "trades": [],
                    "model_hash": "",
                },
                "shadow_state": {"cash": 10000.0, "positions": []},
                "processed_intent_ids": [],
            }

    from quantide.service import shadow_intraday as module

    monkeypatch.setattr(module, "latest_closed_session_slot", lambda now=None: _slot(27, 10, 30))
    monkeypatch.setattr(
        module, "next_session_slot", lambda item: item + datetime.timedelta(minutes=30)
    )
    runner = Runner(store)
    runtime = _runtime()
    runtime.runtime_id = "paper:crash"
    runtime.portfolio_id = "crash"
    assert runner.run(runtime) == 1
    assert store.get_bar("paper:crash", bar_slot_text(_slot(27, 10, 30)), source="dry_run")
    assert runner.run(runtime) == 0


def test_anchor_never_invents_weekday_slots_without_authoritative_calendar(monkeypatch):
    from quantide.service import shadow_intraday as module

    monkeypatch.setattr(module.calendar, "is_trade_day", lambda _day: False)

    assert module.first_slot_at_or_after(_slot(27, 10, 15)) is None


def test_30m_slot_without_a_selection_is_recorded_as_unsupported(tmp_path) -> None:
    """The generic 30m path ranks nothing, so it must not claim a ready signal."""
    from quantide.service import shadow_intraday as module
    from quantide.service.strategy_signals import (
        SHADOW,
        UNSUPPORTED,
        UNSUPPORTED_REASON,
        store_for,
    )

    store = TrackingStore(tmp_path / "shadow-30m-unsupported.db")
    plain = SimpleNamespace()  # neither a ``_decision`` nor a selection

    module._record_shadow_signal(_runtime(), plain, _slot(27, 10, 0), store=store)
    module._record_shadow_signal(_runtime(), None, _slot(27, 10, 30), store=store)

    signal = store_for(store.path).get(
        "paper:p1", source=SHADOW, slot=bar_slot_text(_slot(27, 10, 0)), bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == UNSUPPORTED
    assert signal.status != "ready"
    assert signal.error == UNSUPPORTED_REASON
    assert signal.candidates == ()
    assert signal.targets == ()


def test_30m_still_records_runtime_failures_as_failed(tmp_path) -> None:
    from quantide.service import shadow_intraday as module
    from quantide.service.strategy_signals import FAILED, SHADOW, store_for

    store = TrackingStore(tmp_path / "shadow-30m-failed.db")

    module._record_shadow_signal(
        _runtime(), None, _slot(27, 10, 0), store=store, error="策略未就绪"
    )

    signal = store_for(store.path).get(
        "paper:p1", source=SHADOW, slot=bar_slot_text(_slot(27, 10, 0)), bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == FAILED
    assert signal.error


def test_shadow_signal_record_does_not_change_the_bar_ledger(tmp_path) -> None:
    """Diagnostics must not alter matching / replay bookkeeping for the slot."""
    from quantide.service import shadow_intraday as module

    store = TrackingStore(tmp_path / "shadow-30m-ledger.db")
    slot = _slot(27, 10, 0)
    module._record_shadow_signal(_runtime(), None, slot, store=store, error="boom")

    assert store.get_bar("paper:p1", bar_slot_text(slot), source="dry_run") is None
    assert store.get_bar("paper:p1", bar_slot_text(slot), source="actual") is None


@pytest.mark.parametrize("positional", [False, True])
def test_30m_shadow_next_open_records_the_open_instant_and_price(tmp_path, monkeypatch, positional):
    """Shadow lunch fills persist the bucket open instant and price."""
    store = TrackingStore(tmp_path / "shadow-open-clock.db")
    slot = _slot(27, 11, 30)
    store.ensure_run(
        "paper:p1",
        "p1",
        start_date=slot.date(),
        fill_timing="next_open",
        bar_interval="30m",
        start_slot=bar_slot_text(slot),
    )
    store.save_shadow_state("paper:p1", "p1", cash=100000, positions=[])
    runtime = _runtime()
    slots = [_slot(27, 11, 30), _slot(27, 13, 30)]
    opens = {_slot(27, 11, 30): 10.0, _slot(27, 13, 30): 10.4}
    boundaries = [*slots, _slot(27, 14, 0)]

    def _open_frame(item):
        price = opens[item]
        return pl.DataFrame(
            {
                "date": [item],
                "asset": ["000001.SZ"],
                "open": [price],
                "high": [price + 0.2],
                "low": [price - 0.2],
                "close": [price + 0.05],
                "volume": [100000.0],
                "amount": [1_000_000.0],
                "is_st": [False],
                "up_limit": [price * 1.1],
                "down_limit": [price * 0.9],
            }
        )

    frames = {item: _open_frame(item) for item in slots}
    import quantide.service.shadow_intraday as shadow_module

    next_by_slot = dict(zip(boundaries, boundaries[1:], strict=False))
    monkeypatch.setattr(shadow_module.calendar, "is_trade_day", lambda _: True)
    monkeypatch.setattr(shadow_module.calendar, "floor", lambda now, _: now)
    monkeypatch.setattr(shadow_module.calendar, "shift", lambda item, *_: next_by_slot[item])
    runner = IntradayShadowRunner(store)
    runner.frame = lambda item, runtime: frames.get(item)  # type: ignore[method-assign]

    class _Strategy:
        def __init__(self, broker, config):
            self.broker = broker
            self._decision = None

        async def init(self):
            return None

        async def on_bar(self, bar):
            self._decision = None
            if bar == _slot(27, 11, 30):
                if positional:
                    await self.broker.buy_amount("000001.SZ", 10000, 0, bar)
                else:
                    await self.broker.buy_amount("000001.SZ", 10000)

    class _Loader:
        @staticmethod
        def load_from_cache():
            return {"Dummy30m": _Strategy}

    monkeypatch.setattr("quantide.service.discovery.strategy_loader", _Loader())

    for item in slots:
        assert runner.run(runtime, item) == 1
    bars = {bar["bar_slot"]: bar for bar in store.list_bars("paper:p1", "p1", bar_interval="30m")}
    lunch = bars[bar_slot_text(_slot(27, 13, 30))]["trades"]
    assert lunch and lunch[0]["tm"] == _slot(27, 13, 0).isoformat(timespec="seconds")
    assert lunch[0]["price"] == pytest.approx(opens[_slot(27, 13, 30)])


def test_30m_shadow_missing_target_open_bucket_does_not_fill_from_previous(tmp_path, monkeypatch):
    """A missing target bucket must not price a shadow fill from the prior bucket."""
    store = TrackingStore(tmp_path / "shadow-missing-open.db")
    slot = _slot(27, 11, 30)
    store.ensure_run(
        "paper:p1",
        "p1",
        start_date=slot.date(),
        fill_timing="next_open",
        bar_interval="30m",
        start_slot=bar_slot_text(slot),
    )
    store.save_shadow_state("paper:p1", "p1", cash=100000, positions=[])
    runtime = _runtime()
    slots = [_slot(27, 11, 30), _slot(27, 13, 30)]
    frames = {_slot(27, 11, 30): _frame(_slot(27, 11, 30), 10.0)}
    import quantide.service.shadow_intraday as shadow_module

    next_by_slot = dict(zip(slots, slots[1:], strict=False))
    monkeypatch.setattr(shadow_module.calendar, "is_trade_day", lambda _: True)
    monkeypatch.setattr(shadow_module.calendar, "floor", lambda now, _: now)
    monkeypatch.setattr(shadow_module.calendar, "shift", lambda item, *_: next_by_slot[item])
    runner = IntradayShadowRunner(store)
    runner.frame = lambda item, runtime: frames.get(item)  # type: ignore[method-assign]

    class _Strategy:
        def __init__(self, broker, config):
            self.broker = broker
            self._decision = None

        async def init(self):
            return None

        async def on_bar(self, bar):
            self._decision = None
            if bar == _slot(27, 11, 30):
                await self.broker.buy_amount("000001.SZ", 10000)

    class _Loader:
        @staticmethod
        def load_from_cache():
            return {"Dummy30m": _Strategy}

    monkeypatch.setattr("quantide.service.discovery.strategy_loader", _Loader())

    assert runner.run(runtime, _slot(27, 11, 30)) == 1
    assert runner.run(runtime, _slot(27, 13, 30)) == 0
    assert store.get_bar("paper:p1", bar_slot_text(_slot(27, 13, 30)), source="dry_run") is None


def test_30m_shadow_reads_fill_mode_for_next_open(tmp_path, monkeypatch):
    """A wizard config declares ``fill_mode``; the 30m shadow must still queue."""
    store = TrackingStore(tmp_path / "shadow-mode.db")
    slot = _slot(27, 10, 0)
    store.ensure_run(
        "paper:p1", "p1", start_date=slot.date(), fill_timing="next_open", bar_interval="30m"
    )
    store.save_shadow_state("paper:p1", "p1", cash=100000, positions=[])
    runtime = _runtime()
    runtime.config = {"fill_mode": "next_open", "slippage_pct": 0.0}
    seen: dict[str, str] = {}

    class _Strategy:
        def __init__(self, broker, config):
            self.broker = broker

        async def init(self):
            return None

        async def on_bar(self, bar):
            seen["broker"] = type(self.broker).__name__

    class _Loader:
        @staticmethod
        def load_from_cache():
            return {"Dummy30m": _Strategy}

    monkeypatch.setattr("quantide.service.discovery.strategy_loader", _Loader())
    runner = IntradayShadowRunner(store)

    assert runner._replay(runtime, slot, _frame(slot)) is not None
    assert seen["broker"] == "NextOpenBarBrokerProxy"


def test_30m_shadow_records_failed_signal_when_strategy_class_missing(tmp_path, monkeypatch):
    """R-10/Batch-3: IntradayShadowRunner._replay skips execution and records FAILED."""
    from quantide.service import shadow_intraday as module
    from quantide.service.strategy_signals import FAILED, SHADOW, store_for

    store = TrackingStore(tmp_path / "shadow-30m-missing.db")
    slot = _slot(27, 10, 0)
    store.ensure_run(
        "paper:p1", "p1", start_date=slot.date(), fill_timing="next_open", bar_interval="30m"
    )
    store.save_shadow_state("paper:p1", "p1", cash=100000, positions=[])
    runtime = _runtime()

    from quantide.service.shadow_broker import ShadowBroker as _RealShadowBroker

    broker_calls: list[object] = []

    class _SpyShadowBroker(_RealShadowBroker):
        def __init__(self, **kw):
            broker_calls.append(kw)
            super().__init__(**kw)

    monkeypatch.setattr(module, "ShadowBroker", _SpyShadowBroker)
    monkeypatch.setattr("quantide.service.discovery.strategy_loader.load_from_cache", lambda: {})

    runner = IntradayShadowRunner(store)
    assert runner._replay(runtime, slot, _frame(slot)) is None
    assert broker_calls == []

    signal = store_for(store.path).get(
        "paper:p1", source=SHADOW, slot=bar_slot_text(slot), bar_interval="30m"
    )
    assert signal is not None
    assert signal.status == FAILED
    assert "Dummy30m" in signal.error
