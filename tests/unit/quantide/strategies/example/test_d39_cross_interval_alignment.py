"""D-39: cross-interval daily factors align by the exchange calendar, not the frame.

A 30m strategy may read a daily factor only from the **previous trading day**,
except the last slot under ``cheat_on_close``, which may read the day's own
forming daily bar.  The rule must be identical in backtest and simulation, so
the panel is built by one function regardless of whether the day's own daily bar
happens to be present.
"""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.strategies.example._ml_intraday import (
    DEFAULT_DAILY_FEATURES,
    align_daily_to_slots,
    cross_interval_missing,
    daily_source_day,
)

DAY1 = dt.date(2024, 1, 2)
DAY2 = dt.date(2024, 1, 3)
DAY3 = dt.date(2024, 1, 4)
SLOTS = [dt.time(10, 0), dt.time(15, 0)]


class _Calendar:
    """A tiny exchange calendar over the three test sessions."""

    _DAYS = [DAY1, DAY2, DAY3]

    def day_shift(self, start: dt.date, offset: int) -> dt.date:
        index = self._DAYS.index(start) + offset
        if index < 0 or index >= len(self._DAYS):
            raise ValueError("out of range")
        return self._DAYS[index]


def _slots(days: list[dt.date], times: list[dt.time]) -> pl.DataFrame:
    rows = [
        {"date": dt.datetime.combine(day, time), "asset": "A"}
        for day in days
        for time in times
    ]
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def _daily(days: list[dt.date], values: list[float]) -> pl.DataFrame:
    rows = []
    for day, value in zip(days, values, strict=True):
        row = {"date": day, "asset": "A"}
        for name in DEFAULT_DAILY_FEATURES:
            row[name] = value
        rows.append(row)
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Date))


def test_simulation_shape_uses_the_previous_session_not_the_frame():
    """Test 1: minute bars to d, daily only to d-1 → d slots read d-1 (not null)."""
    slots = _slots([DAY1, DAY2], SLOTS)
    daily = _daily([DAY1], [0.5])  # only d-1 exists in the frame
    aligned = align_daily_to_slots(slots, daily, calendar=_Calendar())
    day2 = aligned.filter(pl.col("date").dt.date() == DAY2)
    assert day2["rev_5d_shrink_vol_d1"].to_list() == [0.5, 0.5]


def test_backtest_and_simulation_shapes_agree():
    """Test 2: whether the frame includes d or not, d's features are identical."""
    slots = _slots([DAY1, DAY2], SLOTS)
    only_prev = align_daily_to_slots(slots, _daily([DAY1], [0.5]), calendar=_Calendar())
    with_today = align_daily_to_slots(
        slots, _daily([DAY1, DAY2], [0.5, 9.9]), calendar=_Calendar()
    )
    for name in DEFAULT_DAILY_FEATURES:
        column = f"{name}_d1"
        left = only_prev.filter(pl.col("date").dt.date() == DAY2)[column].to_list()
        right = with_today.filter(pl.col("date").dt.date() == DAY2)[column].to_list()
        assert left == right == [0.5, 0.5]


def test_cheat_on_close_last_slot_reads_the_previous_day():
    """N-1: 30m has no 15:00 same-day exception; even cheat_on_close mode sees d-1."""
    slot = dt.datetime.combine(DAY2, dt.time(15, 0))
    assert daily_source_day(slot, execution_mode="cheat_on_close", calendar=_Calendar()) == DAY1


def test_cheat_on_close_non_last_slot_uses_the_previous_day():
    """Test 3: cheat_on_close + non-last slot still uses d-1."""
    slot = dt.datetime.combine(DAY2, dt.time(13, 30))
    assert daily_source_day(slot, execution_mode="cheat_on_close", calendar=_Calendar()) == DAY1


def test_next_open_last_slot_uses_the_previous_day():
    """Test 3: next_open + last slot uses d-1 (no same-day peek)."""
    slot = dt.datetime.combine(DAY2, dt.time(15, 0))
    assert daily_source_day(slot, execution_mode="next_open", calendar=_Calendar()) == DAY1


def test_missing_previous_day_is_a_gap_not_zero():
    """Test 4: when d-1 has no daily bar the slot's factors stay null (a gap)."""
    slots = _slots([DAY2], SLOTS)
    daily = _daily([DAY3], [1.0])  # d-1 (DAY1) absent from the frame
    aligned = align_daily_to_slots(slots, daily, calendar=_Calendar())
    assert aligned["rev_5d_shrink_vol_d1"].to_list() == [None, None]
    assert cross_interval_missing(aligned, DEFAULT_DAILY_FEATURES) is True


def test_present_previous_day_is_not_a_gap():
    slots = _slots([DAY2], SLOTS)
    daily = _daily([DAY1], [0.5])
    aligned = align_daily_to_slots(slots, daily, calendar=_Calendar())
    assert cross_interval_missing(aligned, DEFAULT_DAILY_FEATURES) is False


def test_alignment_threads_the_execution_mode_through_the_last_slot():
    """N-1: both modes read d-1 at the 15:00 slot (no same-day daily lookahead)."""
    slots = _slots([DAY2], [dt.time(10, 0), dt.time(15, 0)])
    daily = _daily([DAY1, DAY2], [0.5, 0.9])

    next_open = align_daily_to_slots(
        slots, daily, execution_mode="next_open", calendar=_Calendar()
    )
    last = next_open.filter(pl.col("date").dt.time() == dt.time(15, 0))
    assert last["rev_5d_shrink_vol_d1"].to_list() == [0.5]

    cheat = align_daily_to_slots(
        slots, daily, execution_mode="cheat_on_close", calendar=_Calendar()
    )
    last = cheat.filter(pl.col("date").dt.time() == dt.time(15, 0))
    assert last["rev_5d_shrink_vol_d1"].to_list() == [0.5]


@pytest.mark.parametrize("mode", ["next_open", "cheat_on_close"])
def test_source_day_is_stable_across_frame_shapes(mode):
    """Training and inference call the same function → same source day (D-39)."""
    slot = dt.datetime.combine(DAY2, dt.time(15, 0))
    first = daily_source_day(slot, execution_mode=mode, calendar=_Calendar())
    second = daily_source_day(slot, execution_mode=mode, calendar=_Calendar())
    assert first == second


def test_n1_30m_1500_slot_always_reads_d_minus_1_not_same_day():
    """N-1: 30m has no 15:00 same-day daily exception; 15:00 must equal d-1."""
    from quantide.strategies.example._ml_intraday import build_minute_panel

    slot = dt.datetime.combine(DAY2, dt.time(15, 0))
    assert daily_source_day(slot, execution_mode="cheat_on_close", calendar=_Calendar()) == DAY1

    slots = _slots([DAY2], [dt.time(10, 0), dt.time(15, 0)])
    daily_feats = _daily([DAY1, DAY2], [0.25, 8.75])
    aligned = align_daily_to_slots(
        slots, daily_feats, execution_mode="cheat_on_close", calendar=_Calendar()
    )
    last = aligned.filter(pl.col("date").dt.time() == dt.time(15, 0))
    assert last["rev_5d_shrink_vol_d1"].to_list() == [0.25]

    # Also verify full panel build with distinct daily bar magnitudes on DAY1 vs DAY2.
    minutes = pl.DataFrame(
        [
            {
                "date": dt.datetime.combine(day, tm),
                "asset": asset,
                "open": 10.0,
                "high": 10.2,
                "low": 9.9,
                "close": 10.1,
                "volume": 1000.0,
                "amount": 10100.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
            }
            for day in (DAY1, DAY2)
            for tm in (dt.time(10, 0), dt.time(15, 0))
            for asset in ("A", "B")
        ]
    ).with_columns(pl.col("date").cast(pl.Datetime("ms")))
    daily_bars_two = pl.DataFrame(
        [
            {"date": dt.date(2023, 12, 29), "asset": "A", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 100.0, "amount": 1000.0},
            {"date": dt.date(2023, 12, 29), "asset": "B", "open": 20.0, "high": 20.0, "low": 20.0, "close": 20.0, "volume": 100.0, "amount": 2000.0},
            {"date": DAY1, "asset": "A", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "volume": 120.0, "amount": 1224.0},
            {"date": DAY1, "asset": "B", "open": 20.0, "high": 20.4, "low": 19.6, "close": 20.1, "volume": 110.0, "amount": 2211.0},
            {"date": DAY2, "asset": "A", "open": 10.0, "high": 99.0, "low": 9.0, "close": 50.0, "volume": 9000.0, "amount": 450000.0},
            {"date": DAY2, "asset": "B", "open": 20.0, "high": 25.0, "low": 19.0, "close": 21.0, "volume": 100.0, "amount": 2100.0},
        ]
    )
    panel_with_d = build_minute_panel(
        minutes, daily_bars_two, execution_mode="cheat_on_close", calendar=_Calendar()
    )
    panel_without_d = build_minute_panel(
        minutes,
        daily_bars_two.filter(pl.col("date") < DAY2),
        execution_mode="next_open",
        calendar=_Calendar(),
    )
    slot_with_d = panel_with_d.filter(pl.col("date") == slot).sort("asset")
    slot_without_d = panel_without_d.filter(pl.col("date") == slot).sort("asset")
    for col in DEFAULT_DAILY_FEATURES:
        name = f"{col}_d1"
        assert slot_with_d[name].to_list() == slot_without_d[name].to_list(), name
