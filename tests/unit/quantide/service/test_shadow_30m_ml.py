"""Shadow-Run evidence for the 30m ML strategy: real slots, restart idempotence.

The 30-minute shadow replays closed buckets through the *same* strategy code
the backtest uses.  This test proves the ML path participates — it trades, it
publishes one decision per slot, and a process restart continues from the last
closed slot without re-filling or skipping a window.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quantide.service.runtime_models import StrategyRuntime
from quantide.service.shadow_intraday import IntradayShadowRunner
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.service.strategy_runtime import StrategyRuntimeManager
from quantide.service.strategy_tracking import TrackingStore, bar_slot_text
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

pytest.importorskip("lightgbm")

SLOTS = (
    dt.time(10, 0),
    dt.time(10, 30),
    dt.time(11, 0),
    dt.time(11, 30),
    dt.time(13, 30),
    dt.time(14, 0),
    dt.time(14, 30),
    dt.time(15, 0),
)
DAYS = (dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4), dt.date(2024, 1, 5))
POOL = ["000001.SZ", "600519.SH", "600036.SH", "300750.SZ", "688981.SH"]
CONFIG = {
    "top_k": 2,
    "train_window_bars": 120,
    "retrain_bars": 16,
    "min_history_bars": 20,
    "fill_mode": "next_open",
    "slippage": 0.0,
}


class _Loader:
    """The discovery cache pinned to the real built-in class."""

    def load_from_cache(self) -> dict[str, type]:
        return {"LightGBM30mStrategy": LightGBM30mStrategy}


def _runtime() -> StrategyRuntime:
    return StrategyRuntime(
        runtime_id="paper:p1",
        mode="paper",
        strategy_name="LightGBM30mStrategy",
        strategy_id="s1",
        portfolio_id="p1",
        account_kind="paper",
        status="running",
        config=dict(CONFIG),
        interval="30m",
        symbols=list(POOL),
        principal=1_000_000.0,
    )


def _bars(store: TrackingStore) -> dict[str, tuple[float, int]]:
    found: dict[str, tuple[float, int]] = {}
    for day in DAYS:
        for slot in SLOTS:
            text = bar_slot_text(dt.datetime.combine(day, slot))
            bar = store.get_bar("paper:p1", text, source="dry_run")
            if bar is not None:
                found[text] = (float(bar["nav"]), len(bar.get("trades") or []))
    return found


def _store(root: Path, name: str) -> TrackingStore:
    store = TrackingStore(str(root / name))
    store.ensure_run(
        "paper:p1",
        "p1",
        start_date=DAYS[0],
        fill_timing="next_open",
        bar_interval="30m",
        start_slot=bar_slot_text(dt.datetime.combine(DAYS[0], SLOTS[0])),
    )
    store.save_shadow_state("paper:p1", "p1", cash=1_000_000.0, positions=[])
    return store


@pytest.fixture
def shadow_market(tmp_path, monkeypatch):
    import quantide.service.discovery as discovery

    monkeypatch.setattr(discovery, "strategy_loader", _Loader())
    scratch = tmp_path / "market"
    scratch.mkdir(parents=True, exist_ok=True)
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), scratch, DAYS[0], DAYS[-1], "30m"
    )
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        yield tmp_path


def _run(store: TrackingStore, latest: dt.datetime, monkeypatch) -> int:
    # Route through monkeypatch: this is a process-global clock the tracking
    # tests also rely on, so it must be restored when the test ends.
    monkeypatch.setattr(
        StrategyRuntimeManager, "_latest_completed_30m_bar", staticmethod(lambda _now: latest)
    )
    return IntradayShadowRunner(store).run(_runtime(), latest)


def test_the_ml_strategy_trades_in_the_shadow_run(shadow_market, monkeypatch):
    store = _store(shadow_market, "shadow.db")
    end = dt.datetime.combine(DAYS[-1], SLOTS[-1])
    processed = _run(store, end, monkeypatch)
    assert processed == len(DAYS) * len(SLOTS)
    bars = _bars(store)
    assert len(bars) == len(DAYS) * len(SLOTS)
    assert any(trades for _, trades in bars.values()), "the ML path must place real orders"


def test_restart_continues_without_re_filling_or_skipping(shadow_market, monkeypatch):
    store = _store(shadow_market, "restart.db")
    mid = dt.datetime.combine(DAYS[2], SLOTS[-1])
    first = _run(store, mid, monkeypatch)
    history = _bars(store)
    end = dt.datetime.combine(DAYS[-1], SLOTS[-1])
    second = _run(store, end, monkeypatch)
    assert first == 3 * len(SLOTS)
    assert second == len(SLOTS)
    final = _bars(store)
    # Every slot recorded before the restart must be untouched afterwards.
    for slot, value in history.items():
        assert final[slot] == value
    # The resumed run matches one uninterrupted run.
    straight_store = _store(shadow_market, "straight.db")
    _run(straight_store, end, monkeypatch)
    expected = _bars(straight_store)
    assert set(final) == set(expected)
    for slot, (nav, trades) in expected.items():
        actual_nav, actual_trades = final[slot]
        assert actual_trades == trades
        assert actual_nav == pytest.approx(nav, rel=0.0, abs=1e-9)


def test_each_shadow_slot_records_the_ml_decision(shadow_market, monkeypatch):
    from quantide.service.strategy_signals import SHADOW, store_for

    store = _store(shadow_market, "signals.db")
    end = dt.datetime.combine(DAYS[-1], SLOTS[-1])
    _run(store, end, monkeypatch)
    recorded = store_for(store.path).recent(
        "paper:p1", source=SHADOW, limit=100, bar_interval="30m"
    )
    assert len(recorded) == len(DAYS) * len(SLOTS)
    statuses = {str(item.status or "") for item in recorded}
    assert statuses & {"ready", "empty"}
    assert any(item.engine == "LightGBM" for item in recorded)


def test_training_watermark_and_rankings_survive_restart(shadow_market, monkeypatch):
    from quantide.service.strategy_signals import SHADOW, store_for
    from quantide.strategies.example import lightgbm_30m

    # The loader retains the prior built-in while discovery exposes a new
    # class object from the same definition. Keep the replacement test-local.
    reloaded = type(
        LightGBM30mStrategy.__name__,
        LightGBM30mStrategy.__bases__,
        {
            "__module__": LightGBM30mStrategy.__module__,
            "PARAMS": LightGBM30mStrategy.PARAMS,
            "__init__": LightGBM30mStrategy.__init__,
        },
    )
    monkeypatch.setattr(lightgbm_30m, "LightGBM30mStrategy", reloaded)

    trained = []
    original = LightGBM30mStrategy.maybe_retrain

    def observe(self, tm, elapsed_bars):
        success = original(self, tm, elapsed_bars)
        if success:
            trained.append(tm)
        return success

    monkeypatch.setattr(LightGBM30mStrategy, "maybe_retrain", observe)
    straight = _store(shadow_market, "continuous.db")
    end = dt.datetime.combine(DAYS[-1], SLOTS[-1])
    assert _run(straight, end, monkeypatch) == 32
    assert len(trained) == 1
    resumed = _store(shadow_market, "resumed.db")
    assert _run(resumed, dt.datetime.combine(DAYS[2], SLOTS[-1]), monkeypatch) == 24
    assert _run(TrackingStore(resumed.path), end, monkeypatch) == 8
    assert len(trained) == 2 and trained[0] == trained[1]

    def decisions(store):
        rows = store_for(store.path).recent("paper:p1", source=SHADOW, limit=32, bar_interval="30m")
        assert len(rows) == 32
        return [(r.slot, r.candidates, r.targets) for r in rows]

    assert decisions(straight) == decisions(resumed)

    def ledger(store):
        rows = store.list_bars("paper:p1", source="dry_run")
        assert len(rows) == 32
        assert rows[-1]["model_hash"]
        keys = ("bar_slot", "cash", "positions", "trades", "nav", "model_hash")
        return [tuple(r[key] for key in keys) for r in rows]

    assert ledger(straight) == ledger(resumed)
