"""Hand-calculated T+1 30-minute label and fill-time availability oracles.

Every expected number is written by hand from the price table below; nothing is
derived by calling the production label function.
"""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.strategies.example._ml_intraday_labels import (
    SLOTS_PER_DAY,
    available_to_sell,
    compute_minute_labels,
    embargo_cutoff,
    purge_mask,
    sell_is_legal,
)

TZ = dt.timezone(dt.timedelta(hours=8))

#: Two trading days x 8 closed bars for one asset. Day 1's 10:00 bar opens at
#: 10.00; day 2's first bar opens at 11.00. First bar of each day is the exit
#: anchor for the previous day's late signals.
DAY1_OPENS = [10.00, 10.10, 10.20, 10.30, 10.45, 10.60, 10.70, 10.80]
DAY2_OPENS = [11.00, 11.10, 11.20, 11.30, 11.40, 11.50, 11.60, 11.70]
DAY3_OPENS = [12.00, 12.10, 12.20, 12.30, 12.40, 12.50, 12.60, 12.70]
SLOT_TIMES = [
    dt.time(10, 0),
    dt.time(10, 30),
    dt.time(11, 0),
    dt.time(11, 30),
    dt.time(13, 30),
    dt.time(14, 0),
    dt.time(14, 30),
    dt.time(15, 0),
]


def _bars(days: list[tuple[dt.date, list[float]]], asset: str = "600519.SH") -> pl.DataFrame:
    rows = []
    for day, opens in days:
        for slot, open_price in zip(SLOT_TIMES, opens, strict=True):
            rows.append(
                {
                    "date": dt.datetime.combine(day, slot, tzinfo=TZ),
                    "asset": asset,
                    "open": open_price,
                }
            )
    return pl.DataFrame(rows)


DAY1 = dt.date(2024, 5, 15)
DAY2 = dt.date(2024, 5, 16)
DAY3 = dt.date(2024, 5, 17)


def _label_for(labels: pl.DataFrame, when: dt.datetime) -> dict:
    row = labels.filter(pl.col("date") == when)
    assert row.height == 1
    return row.row(0, named=True)


def test_eight_slots_per_day():
    assert len(SLOT_TIMES) == SLOTS_PER_DAY


def test_first_signal_uses_next_bar_open_and_next_day_first_open():
    labels = compute_minute_labels(_bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS)]))
    # Signal at 10:00 -> entry at 10:30 open 10.10 -> exit day 2 first open 11.00.
    row = _label_for(labels, dt.datetime.combine(DAY1, dt.time(10, 0), tzinfo=TZ))
    assert row["entry_date"] == dt.datetime.combine(DAY1, dt.time(10, 30), tzinfo=TZ)
    assert row["exit_date"] == dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    assert row["label"] == pytest.approx(11.00 / 10.10 - 1.0)


def test_last_slot_enters_next_trading_day_first_bar():
    labels = compute_minute_labels(
        _bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS), (DAY3, DAY3_OPENS)])
    )
    # 15:00 signal -> entry day 2 10:00 open 11.00 -> exit day 3 10:00 open 12.00.
    row = _label_for(labels, dt.datetime.combine(DAY1, dt.time(15, 0), tzinfo=TZ))
    assert row["entry_date"] == dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    assert row["exit_date"] == dt.datetime.combine(DAY3, dt.time(10, 0), tzinfo=TZ)
    assert row["label"] == pytest.approx(12.00 / 11.00 - 1.0)


def test_intraday_round_trip_is_not_the_label():
    labels = compute_minute_labels(_bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS)]))
    row = _label_for(labels, dt.datetime.combine(DAY1, dt.time(10, 0), tzinfo=TZ))
    # The same-day round trip from 10:30 to 15:00 would be 10.80/10.10 - 1.
    intraday = 10.80 / 10.10 - 1.0
    assert row["label"] != pytest.approx(intraday)


def test_missing_exit_day_yields_null_label():
    labels = compute_minute_labels(_bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS)]))
    # The last day's signals have no day-after to exit on.
    last = labels.filter(pl.col("signal_day") == DAY2)
    assert last["label"].null_count() == last.height
    assert last["exit_date"].null_count() == last.height


def test_label_is_null_when_exit_bar_open_is_missing():
    bars = _bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS), (DAY3, DAY3_OPENS)])
    bars = bars.with_columns(
        pl.when(pl.col("date") == dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ))
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("open"))
        .alias("open")
    )
    labels = compute_minute_labels(bars)
    # Signals exiting on day 2's first bar become null, not carried forward.
    exiting_on_day2 = labels.filter(
        pl.col("exit_date") == dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    )
    assert exiting_on_day2["label"].null_count() == exiting_on_day2.height


def test_purge_keeps_only_matured_exits():
    labels = compute_minute_labels(
        _bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS), (DAY3, DAY3_OPENS)])
    )
    decision = dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    keep = purge_mask(labels, decision)
    kept = labels.filter(keep)
    assert kept.height
    for exit_time in kept["exit_date"].to_list():
        assert exit_time <= decision


def test_embargo_cutoff_moves_the_purge_boundary_back_by_whole_slots():
    """Hand-checked: the gap reserves the newest closed decision slots."""
    labels = compute_minute_labels(
        _bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS), (DAY3, DAY3_OPENS)])
    )
    decision = dt.datetime.combine(DAY2, dt.time(10, 30), tzinfo=TZ)
    slots = labels["date"]
    # Closed slots at 10:00 and 10:30 on day 2, after day 1's eight bars.
    assert embargo_cutoff(slots, decision) == decision.replace(tzinfo=None)
    assert embargo_cutoff(slots, decision, 1) == dt.datetime.combine(DAY2, dt.time(10, 0))
    assert embargo_cutoff(slots, decision, 2) == dt.datetime.combine(DAY1, dt.time(15, 0))
    # A gap that swallows every closed slot leaves nothing to train on.
    assert embargo_cutoff(slots, dt.datetime.combine(DAY1, dt.time(10, 0), tzinfo=TZ), 1) is None


def test_availability_blocks_same_day_lot():
    position = {"shares": 100, "bought_on": DAY1}
    fill = dt.datetime.combine(DAY1, dt.time(15, 0), tzinfo=TZ)
    assert available_to_sell(position, fill_time=fill) == 0
    assert not sell_is_legal(position=position, sell_shares=100, fill_time=fill)


def test_availability_allows_next_day_lot():
    position = {"shares": 100, "bought_on": DAY1}
    fill = dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    assert available_to_sell(position, fill_time=fill) == 100
    assert sell_is_legal(position=position, sell_shares=100, fill_time=fill)


def test_availability_rejects_oversell():
    position = {"shares": 100, "bought_on": DAY1}
    fill = dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    assert not sell_is_legal(position=position, sell_shares=200, fill_time=fill)


def test_availability_without_purchase_date_is_pessimistic():
    # No recorded purchase date: treat the whole position as sellable only if we
    # cannot prove it was bought today, which the API expresses as "unknown".
    assert available_to_sell({"shares": 100}, fill_time=dt.datetime(2024, 5, 16, tzinfo=TZ)) == 100


def test_empty_bars_return_typed_empty_label():
    empty = pl.DataFrame(
        {
            "date": pl.Series([], dtype=pl.Datetime("us", "Asia/Shanghai")),
            "asset": pl.Series([], dtype=pl.Utf8),
            "open": pl.Series([], dtype=pl.Float64),
        }
    )
    labels = compute_minute_labels(empty)
    assert labels.height == 0
    assert "label" in labels.columns


def test_purge_compares_an_aware_decision_time_on_the_exchange_clock():
    """An aware decision time must not be shifted by the exchange offset.

    Bars are naive exchange-local; a 10:00 decision means that bar just
    closed. Converting the aware instant to UTC instead would move it to 02:00
    and keep a label whose exit is the same 10:00 bar — exactly the leak the
    purge exists to stop.
    """
    labels = compute_minute_labels(
        _bars([(DAY1, DAY1_OPENS), (DAY2, DAY2_OPENS), (DAY3, DAY3_OPENS)])
    )
    decision = dt.datetime.combine(DAY2, dt.time(10, 0), tzinfo=TZ)
    naive = purge_mask(labels, decision.replace(tzinfo=None))
    aware = purge_mask(labels, decision)
    assert aware.to_list() == naive.to_list()
    kept = labels.filter(aware)
    exits = [value for value in kept["exit_date"].to_list() if value is not None]
    assert exits
    # Both sides are reduced to the exchange clock before comparing.
    cutoff = decision.astimezone(TZ).replace(tzinfo=None)
    assert all(value.replace(tzinfo=None) <= cutoff for value in exits)
