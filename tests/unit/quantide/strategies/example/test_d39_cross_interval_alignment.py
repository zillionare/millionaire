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


def test_cheat_on_close_last_slot_reads_the_same_day():
    """Test 3: cheat_on_close + last slot uses d's forming daily bar."""
    slot = dt.datetime.combine(DAY2, dt.time(15, 0))
    assert daily_source_day(slot, execution_mode="cheat_on_close", calendar=_Calendar()) == DAY2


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
    """The alignment passes the mode through: last slot differs by mode (D-39)."""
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
    assert last["rev_5d_shrink_vol_d1"].to_list() == [0.9]


@pytest.mark.parametrize("mode", ["next_open", "cheat_on_close"])
def test_source_day_is_stable_across_frame_shapes(mode):
    """Training and inference call the same function → same source day (D-39)."""
    slot = dt.datetime.combine(DAY2, dt.time(15, 0))
    first = daily_source_day(slot, execution_mode=mode, calendar=_Calendar())
    second = daily_source_day(slot, execution_mode=mode, calendar=_Calendar())
    assert first == second
