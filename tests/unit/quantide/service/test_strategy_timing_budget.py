"""AC-5322: the 30m strategy's per-slot latency stays inside its budget.

The contract is "one slot's feature computation plus inference finishes well
before the next bar opens": FR-5302 sets the acceptance at p95 ≤ 5 s and
≤ 40 s for a whole session's eight slots on the default pool. This measures the
real strategy on the offline sample; the assertion uses the contract bound, so
a slower machine reports a slow measurement rather than a weakened budget.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import statistics
import tempfile
import time
from pathlib import Path

import polars as pl
import pytest

from quantide.service.shadow_broker import ShadowBroker
from quantide.service.strategy_market import (
    offline_market,
    prepare_request_market,
    sample_root,
)
from quantide.strategies.example.lightgbm_30m import LightGBM30mStrategy

pytest.importorskip("lightgbm")

#: FR-5302 acceptance bounds.
SLOT_P95_BUDGET_MS = 5_000.0
SESSION_BUDGET_MS = 40_000.0
SLOTS_PER_SESSION = 8
#: Bars processed before measuring, so model construction is not the metric.
WARMUP_SLOTS = 8


def test_single_slot_p95_is_inside_the_budget():
    scratch = Path(tempfile.mkdtemp(prefix="quantide-bench-"))
    start, end = dt.date(2024, 1, 2), dt.date(2024, 1, 10)
    daily, minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), scratch, start, end, "30m"
    )
    with offline_market(daily, minutes, calendar_path, stock_path, scratch):
        timings = _measure_slots(scratch, start, end)
    assert len(timings) > WARMUP_SLOTS, "the sample must provide measurable slots"
    warmed = sorted(timings[WARMUP_SLOTS:])
    p95 = warmed[max(0, int(len(warmed) * 0.95) - 1)]
    per_session = statistics.mean(warmed) * SLOTS_PER_SESSION
    print(
        f"\n30m slot latency: n={len(warmed)} p50={statistics.median(warmed):.1f}ms "
        f"p95={p95:.1f}ms max={max(warmed):.1f}ms session≈{per_session:.0f}ms"
    )
    assert p95 <= SLOT_P95_BUDGET_MS, f"single-slot p95 {p95:.1f}ms exceeds the budget"
    assert per_session <= SESSION_BUDGET_MS, "a session's eight slots exceed the budget"


def _measure_slots(scratch: Path, start: dt.date, end: dt.date) -> list[float]:
    from quantide.data.models.minute_bars import minute_bars

    frame = minute_bars.get_bars_in_range(start, end, adjust=None, eager_mode=True)
    assert isinstance(frame, pl.DataFrame)
    slots = sorted(set(frame["date"].cast(pl.Datetime("ms")).to_list()))
    broker = ShadowBroker(
        portfolio_id="bench",
        principal=1_000_000,
        config={"fill_mode": "next_open", "slippage": 0.0},
        trade_date=start,
        cash=1_000_000,
        positions=[],
    )
    strategy = LightGBM30mStrategy(broker, {"top_k": 3})
    strategy.log = lambda *args, **kwargs: None
    asyncio.run(strategy.init())
    timings: list[float] = []
    for slot in slots:
        rows = {str(row["asset"]): row for row in frame.filter(pl.col("date") == slot).to_dicts()}
        broker._bar_rows = rows
        broker._bar_interval = "30m"
        broker._bar_time = slot
        broker._price_cache.clear()
        started = time.perf_counter()
        asyncio.run(strategy.on_bar(slot))
        timings.append((time.perf_counter() - started) * 1000.0)
    return timings
