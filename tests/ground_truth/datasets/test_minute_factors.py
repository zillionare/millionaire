"""Hand-calculated oracles for the 30m built-in factors and the alignment rule.

Every expected value is written out by hand from the input table; the tests
never call the production function to derive its own expectation.
"""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.factors.minute_factors import (
    MINUTE_FACTOR_IDS,
    compute_minute_features,
    m30_limit_distance,
    m30_open_return,
    m30_realized_vol,
    m30_volume_ratio,
    m30_vwap_dev,
)
from quantide.strategies.example._ml_intraday import align_daily_to_slots

DAY1 = dt.date(2024, 1, 2)
DAY2 = dt.date(2024, 1, 3)


def _frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def _bars(
    day: dt.date, prices: list[tuple[str, float, float, float, float, float | None]]
) -> list[dict]:
    """(slot, open, close, volume, amount, up_limit) rows for one asset."""
    return [
        {
            "date": dt.datetime.combine(day, dt.time.fromisoformat(slot)),
            "asset": "A",
            "open": open_,
            "close": close,
            "volume": volume,
            "amount": amount,
            "up_limit": up_limit,
        }
        for slot, open_, close, volume, amount, up_limit in prices
    ]


#: Two sessions of hand-picked bars. Session 1: 10.00 -> 10.20 -> 10.10.
#: ``amount`` is thousand CNY and ``volume`` is hands, per the storage contract:
#: 100 hands at 10.20 CNY is 1020 CNY = 102.0 thousand CNY.
SESSION_ONE = _bars(
    DAY1,
    [
        ("10:00", 10.0, 10.2, 100.0, 102.0, 11.0),
        ("10:30", 10.2, 10.1, 200.0, 202.0, 11.0),
        ("11:00", 10.1, 10.4, 0.0, 0.0, None),
    ],
)
SESSION_TWO = _bars(
    DAY2,
    [
        ("10:00", 20.0, 20.2, 50.0, 101.0, 22.0),
        ("10:30", 20.2, 20.1, 60.0, 120.6, 22.0),
    ],
)


def test_open_return_is_measured_from_the_first_bar_of_the_session():
    frame = _frame(SESSION_ONE + SESSION_TWO)
    values = m30_open_return(frame).to_list()
    # Day 1 anchored at 10.0: 10.2/10.0-1=0.02, 10.1/10.0-1=0.01, 10.4/10.0-1=0.04
    # Day 2 anchored at 20.0: 20.2/20.0-1=0.01, 20.1/20.0-1=0.005
    assert values == pytest.approx([0.02, 0.01, 0.04, 0.01, 0.005])


def test_vwap_deviation_uses_the_session_cumulative_vwap():
    frame = _frame(SESSION_ONE + SESSION_TWO)
    values = m30_vwap_dev(frame).to_list()
    # Stored amount is thousand CNY and volume is hands, so VWAP in CNY is
    # cum_amount * 10 / cum_volume.
    # Day 1 bar 1: vwap=102*10/100=10.2 -> 10.2/10.2-1=0
    # Day 1 bar 2: vwap=(102+202)*10/300=10.1333.. -> 10.1/10.1333-1=-0.003289..
    # Day 1 bar 3: volume 0 -> cumulative volume still 300, vwap unchanged -> 10.4/10.1333-1
    # Day 2 bar 1: 101*10/50=20.2 -> 0
    expected = [
        0.0,
        10.1 / ((102.0 + 202.0) * 10.0 / 300.0) - 1.0,
        10.4 / ((102.0 + 202.0) * 10.0 / 300.0) - 1.0,
        0.0,
        20.1 / ((101.0 + 120.6) * 10.0 / 110.0) - 1.0,
    ]
    assert values == pytest.approx(expected)


def test_vwap_deviation_matches_the_canonical_storage_unit_example():
    """RC1 sample: close 23.06 CNY, 14547 hands, 33545.382 thousand CNY."""
    frame = _frame(_bars(DAY1, [("10:00", 23.0, 23.06, 14547.0, 33545.382, 25.0)]))
    values = m30_vwap_dev(frame).to_list()
    # 33545.382 * 10 / 14547 = 23.06 exactly, so the deviation is 0.
    assert values == pytest.approx([0.0], abs=1e-12)


def test_volume_ratio_is_null_until_the_window_is_full():
    rows = []
    for index in range(10):
        rows.append(
            {
                "date": dt.datetime.combine(DAY1, dt.time(10, 0))
                + dt.timedelta(minutes=30 * index),
                "asset": "A",
                "open": 10.0,
                "close": 10.0,
                "volume": 100.0 if index < 8 else 300.0,
                "amount": 1000.0,
                "up_limit": 11.0,
            }
        )
    frame = _frame(rows)
    values = m30_volume_ratio(frame, window=8).to_list()
    assert values[:8] == [None] * 8
    # bar 8: mean(previous 8) = 8*100/8 = 100 -> 300/100 = 3
    # bar 9: previous 8 are seven 100s and the 300 at bar 8 -> 1000/8 = 125 -> 300/125
    assert values[8:] == pytest.approx([3.0, 2.4])


def test_realized_vol_is_the_session_sample_std_of_log_returns():
    frame = _frame(SESSION_ONE + SESSION_TWO)
    values = m30_realized_vol(frame).to_list()
    # Day 1 bar-to-bar returns: ln(10.1/10.2) and ln(10.4/10.1); the first bar
    # of a session has no previous close inside the session, so it is excluded.
    import math

    returns = [math.log(10.1 / 10.2), math.log(10.4 / 10.1)]
    mean = sum(returns) / 2
    variance = sum((value - mean) ** 2 for value in returns) / 1
    expected_day1 = math.sqrt(variance)
    # Only one return so far at day-1 bar 2 -> null; defined from bar 3 on.
    assert values[0] is None
    assert values[1] is None
    assert values[2] == pytest.approx(expected_day1)
    assert values[3] is None
    assert values[4] is None


def test_limit_distance_is_null_when_the_limit_price_is_unknown():
    frame = _frame(SESSION_ONE)
    values = m30_limit_distance(frame).to_list()
    assert values[:2] == pytest.approx([(11.0 - 10.2) / 10.2, (11.0 - 10.1) / 10.1])
    assert values[2] is None


def test_every_factor_is_grouped_by_asset():
    rows = _frame(SESSION_ONE + SESSION_TWO).with_columns(
        pl.when(pl.col("asset") == "A").then(pl.lit("A")).otherwise(pl.lit("A")).alias("asset")
    )
    single = compute_minute_features(rows)
    other = _frame(
        [
            {**row, "asset": "B", "open": row["open"] * 3, "close": row["close"] * 3}
            for row in SESSION_ONE + SESSION_TWO
        ]
    )
    combined = compute_minute_features(pl.concat([rows, other]))
    for factor_id in MINUTE_FACTOR_IDS:
        left = single[factor_id].to_list()
        right = combined.filter(pl.col("asset") == "A")[factor_id].to_list()
        assert left == pytest.approx(right, nan_ok=True), factor_id


def test_features_expose_every_contract_id():
    frame = compute_minute_features(_frame(SESSION_ONE))
    assert set(MINUTE_FACTOR_IDS) <= set(frame.columns)


class _Calendar:
    """A fixed exchange calendar so D-39's previous_session is deterministic."""

    def __init__(self, days: list[dt.date]) -> None:
        self._days = days

    def day_shift(self, start: dt.date, offset: int) -> dt.date:
        return self._days[self._days.index(start) + offset]


def test_daily_factors_align_from_the_next_session_only():
    slots = pl.DataFrame(
        {
            "date": [
                dt.datetime(2024, 1, 2, 10, 0),
                dt.datetime(2024, 1, 2, 15, 0),
                dt.datetime(2024, 1, 3, 10, 0),
            ],
            "asset": ["A", "A", "A"],
        }
    ).with_columns(pl.col("date").cast(pl.Datetime("ms")))
    daily = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 1), dt.date(2024, 1, 2), dt.date(2024, 1, 3)],
            "asset": ["A", "A", "A"],
            "rev_5d_shrink_vol": [0.1, 0.2, 0.3],
            "ma20_slope": [1.0, 2.0, 3.0],
            "intraday_ret": [0.0, 0.0, 0.0],
            "overnight_gap": [0.0, 0.0, 0.0],
            "vol_ratio_5_20": [0.0, 0.0, 0.0],
        }
    )
    calendar = _Calendar([dt.date(2024, 1, 1), dt.date(2024, 1, 2), dt.date(2024, 1, 3)])
    aligned = align_daily_to_slots(slots, daily, calendar=calendar).sort("date")
    values = aligned["rev_5d_shrink_vol_d1"].to_list()
    # 2024-01-02 slots see 2024-01-01's value; 2024-01-03 sees 2024-01-02's.
    assert values == pytest.approx([0.1, 0.1, 0.2])
    assert aligned.height == slots.height


def test_alignment_never_leaks_the_same_day_value():
    slots = pl.DataFrame({"date": [dt.datetime(2024, 1, 2, 10, 0)], "asset": ["A"]}).with_columns(
        pl.col("date").cast(pl.Datetime("ms"))
    )
    daily = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 2)],
            "asset": ["A"],
            "rev_5d_shrink_vol": [0.9],
            "ma20_slope": [9.0],
            "intraday_ret": [0.0],
            "overnight_gap": [0.0],
            "vol_ratio_5_20": [0.0],
        }
    )
    calendar = _Calendar([dt.date(2024, 1, 1), dt.date(2024, 1, 2), dt.date(2024, 1, 3)])
    aligned = align_daily_to_slots(slots, daily, calendar=calendar)
    assert aligned["rev_5d_shrink_vol_d1"].to_list() == [None]
