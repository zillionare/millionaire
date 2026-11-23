"""Hand-calculated oracles for the dataset contracts (AC-5203/5204/5205/5206).

Expected values are written out by hand here; the tests must never derive them
by calling the production validator or comparator.
"""

from __future__ import annotations

import datetime as dt

import polars as pl

# --- AC-5205: listing intervals -------------------------------------------------

SECURITIES = pl.DataFrame(
    {
        "asset": ["A.SZ", "B.SZ", "C.SZ", "D.SZ", "E.SZ"],
        "exchange": ["SZ", "SZ", "SZ", "SZ", "SZ"],
        "sec_type": ["stock"] * 5,
        "list_date": [
            dt.date(2020, 1, 2),
            dt.date(2020, 1, 2),
            dt.date(2024, 6, 3),
            dt.date(2015, 5, 4),
            dt.date(2018, 3, 1),
        ],
        "delist_date": [None, dt.date(2024, 6, 3), None, None, dt.date(2023, 9, 15)],
        "list_status": ["L", "D", "L", "P", "D"],
        "name": ["A", "B", "C", "D", "E"],
        "pinyin": ["A", "B", "C", "D", "E"],
    }
)

#: (query date, expected assets on that date) — computed by hand from the table.
SECURITIES_ON = [
    (dt.date(2021, 6, 1), ["A.SZ", "B.SZ", "D.SZ", "E.SZ"]),
    (dt.date(2024, 6, 3), ["A.SZ", "C.SZ", "D.SZ"]),
    (dt.date(2024, 6, 4), ["A.SZ", "C.SZ", "D.SZ"]),
    (dt.date(2020, 1, 2), ["A.SZ", "B.SZ", "D.SZ", "E.SZ"]),
    (dt.date(2020, 1, 1), ["D.SZ", "E.SZ"]),
    (dt.date(2023, 9, 15), ["A.SZ", "B.SZ", "D.SZ"]),
    (dt.date(2023, 9, 14), ["A.SZ", "B.SZ", "D.SZ", "E.SZ"]),
]

# --- AC-5204: unit conversion ---------------------------------------------------

#: (asset, day, raw volume in shares, raw amount in yuan, expected hands, expected thousand-yuan)
UNIT_ROWS = [
    ("600000.SH", dt.date(2024, 3, 4), 12_345_600, 98_765_400.0, 123_456.0, 98_765.4),
    ("600000.SH", dt.date(2024, 3, 5), 5_000_000, 40_000_000.0, 50_000.0, 40_000.0),
    ("000001.SZ", dt.date(2024, 3, 4), 1_000, 8_000.0, 10.0, 8.0),
    ("000001.SZ", dt.date(2024, 3, 5), 0, 0.0, 0.0, 0.0),
    ("300750.SZ", dt.date(2024, 3, 4), 200_000, 36_000_000.0, 2_000.0, 36_000.0),
]

# --- AC-5206: 30-minute slots ---------------------------------------------------

NORMAL_SLOTS = [
    "10:00",
    "10:30",
    "11:00",
    "11:30",
    "13:30",
    "14:00",
    "14:30",
    "15:00",
]

#: An early-close day (2016-01-07 circuit breaker) ends at 09:57, so only the
#: 10:00 slot exists and it must be flagged as an early close, not a gap.
EARLY_CLOSE_SLOTS = ["10:00"]

# --- AC-5203: missing-value semantics -------------------------------------------

#: (status, value column value, expected L1 verdict)
MISSING_SEMANTICS = [
    ("ok", 10.5, "PASS"),
    ("suspended", None, "PASS"),
    ("no_permission", None, "PASS"),
    ("unpublished", None, "PASS"),
    ("not_applicable", None, "PASS"),
    ("ok", None, "FAIL"),
    ("unpublished", 0.0, "FAIL"),
    ("not_applicable", 1.0, "FAIL"),
    ("bogus", None, "FAIL"),
]
