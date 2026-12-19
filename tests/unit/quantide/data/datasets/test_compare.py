"""L2 comparison tolerance boundaries, hints and first-difference ordering."""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from quantide.data.datasets.compare import compare_frames, missing_keys

DAY = dt.date(2024, 5, 15)


def _bar(**overrides) -> pl.DataFrame:
    row = {
        "date": DAY,
        "asset": "600519.SH",
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.5,
        "volume": 12_345.0,
        "amount": 98_765.4,
        "price_status": "ok",
    }
    row.update(overrides)
    return pl.DataFrame([row])


@pytest.mark.parametrize(
    ("field", "expected", "got", "matches"),
    [
        ("close", 10.0, 10.0, True),
        # 1e-9 is a float guard, not a business tolerance: exact boundary values
        # are not representable, so the cases sit clearly inside and outside it.
        ("close", 10.0, 10.0 + 1e-10, True),
        ("close", 10.0, 10.0 + 1e-8, False),
        ("close", 10.0, 10.004, False),
        ("close", 10.0, 10.006, False),
        ("volume", 100.0, 100.0 + 1e-10, True),
        ("volume", 100.0, 100.0 + 1e-6, False),
        ("amount", 1_000_000.0, 1_000_000.0 * (1 + 9e-7), True),
        ("amount", 1_000_000.0, 1_000_000.0 * (1 + 2e-6), False),
        ("price_status", "ok", "suspended", False),
        ("price_status", "ok", "ok", True),
    ],
)
def test_tolerance_boundaries(field, expected, got, matches):
    base = _bar()
    other = _bar(**{field: got})
    base = base.with_columns(pl.lit(expected).alias(field))
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert (not differences) is matches


def test_display_only_fields_are_not_compared():
    base = pl.DataFrame(
        {
            "asset": ["600519.SH"],
            "exchange": ["SH"],
            "sec_type": ["stock"],
            "list_date": [dt.date(2001, 8, 27)],
            "delist_date": [None],
            "list_status": ["L"],
            "name": ["贵州茅台"],
            "pinyin": ["gzmt"],
        }
    )
    other = base.with_columns(pl.lit("别的名字").alias("name"), pl.lit("other").alias("pinyin"))
    assert compare_frames("security_list", base, other, ["asset"]) == []


def test_adjust_is_compared_by_sign_only():
    base = pl.DataFrame(
        {
            "date": [DAY],
            "asset": ["600519.SH"],
            "adjust": [2.5],
            "status": ["ok"],
            "factor_type": [None],
            "anchor_date": [None],
        }
    )
    other = base.with_columns(pl.lit(3.75).alias("adjust"))
    assert compare_frames("adj_factor", base, other, ["date", "asset"]) == []
    zeroed = base.with_columns(pl.lit(0.0).alias("adjust"))
    assert compare_frames("adj_factor", base, zeroed, ["date", "asset"])


def test_volume_hint_mentions_share_to_hand():
    base = _bar()
    other = _bar(volume=1_234_500.0)
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert differences
    assert differences[0].field == "volume"
    assert differences[0].hint and "手" in differences[0].hint


def test_amount_hint_mentions_kilo_yuan_when_reported_in_ten_thousands():
    """AC-5204: an amount submitted in 万元 is a unit FAIL with a concrete hint."""
    base = _bar()
    other = _bar(amount=98.7654)  # the same value divided by 1000 again
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert differences
    assert differences[0].field == "amount"
    assert differences[0].hint and "千元" in differences[0].hint


def test_rounding_hint_for_close_prices():
    base = _bar(close=100.5)
    other = _bar(close=100.4)
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert differences
    assert differences[0].hint and "舍入" in differences[0].hint


def test_differences_are_sorted_by_date_asset_field():
    base = pl.DataFrame(
        {
            "date": [DAY, DAY + dt.timedelta(days=1)],
            "asset": ["600519.SH", "600519.SH"],
            "open": [10.0, 11.0],
            "high": [11.0, 12.0],
            "low": [9.0, 10.0],
            "close": [10.5, 11.5],
            "volume": [1.0, 2.0],
            "amount": [1.0, 2.0],
            "price_status": ["ok", "ok"],
        }
    )
    other = base.with_columns(
        pl.lit(0.0).alias("close"), pl.lit(0.0).alias("open")
    )
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert [(item.date, item.field) for item in differences] == [
        (DAY.isoformat(), "close"),
        (DAY.isoformat(), "open"),
        ((DAY + dt.timedelta(days=1)).isoformat(), "close"),
        ((DAY + dt.timedelta(days=1)).isoformat(), "open"),
    ]


def test_case_label_is_carried_into_difference():
    base = _bar(case="limit_20pct")
    other = _bar(close=99.0)
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert differences[0].case == "limit_20pct"


def test_missing_keys_reports_unreturned_sample_rows():
    base = pl.DataFrame({"date": [DAY, DAY], "asset": ["A.SH", "B.SH"]})
    other = pl.DataFrame({"date": [DAY], "asset": ["A.SH"]})
    assert missing_keys(base, other, ["date", "asset"]) == [(DAY, "B.SH")]


def test_empty_expected_produces_no_differences():
    other = _bar()
    assert compare_frames("bars:1d", pl.DataFrame(), other, ["date", "asset"]) == []
    assert compare_frames("bars:1d", other, pl.DataFrame(), ["date", "asset"]) == []


def test_tolerance_constants_are_unchanged():
    """Decision 3: tolerances stay exact; hints/summary never relax them."""
    from quantide.data.datasets import compare

    assert compare.PRICE_ABS_TOLERANCE == 1e-9
    assert compare.VOLUME_ABS_TOLERANCE == 1e-9
    assert compare.AMOUNT_RELATIVE_TOLERANCE == 1e-6


@pytest.mark.parametrize(
    ("field", "expected", "got", "hint_part"),
    [
        ("volume", 1_000.0, 1_000.02, "轻微跨源取整差异"),
        ("volume", 1_000.0, 1_000.4, "轻微跨源取整差异"),
        ("volume", 1_000.0, 1_050.0, "与基准样本不一致"),
        ("volume", 100.0, 10_000.0, "单位不是手"),
        ("volume", 10_000.0, 100.0, "单位不是手"),
        ("amount", 1_000_000.0, 1_000_300.0, "轻微跨源取整差异"),
        ("amount", 1_000_000.0, 1_100_000.0, "与基准样本不一致"),
        ("amount", 1_000_000.0, 5_000_000.0, "单位不是千元"),
        ("amount", 1_000_000.0, 100_000.0, "单位不是千元"),
    ],
)
def test_volume_amount_hints_distinguish_rounding_from_unit_errors(
    field, expected, got, hint_part
):
    base = _bar().with_columns(pl.lit(expected).alias(field))
    other = _bar(**{field: got})
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    assert differences and differences[0].field == field
    assert hint_part in (differences[0].hint or "")


def test_volume_and_amount_non_positive_differences_are_not_unit_hints():
    base = _bar(volume=0.0, amount=0.0)
    other = _bar(volume=1.0, amount=1.0)
    differences = compare_frames("bars:1d", base, other, ["date", "asset"])
    hints = {item.field: item.hint for item in differences}
    assert "单位不是" not in (hints["volume"] or "")
    assert "单位不是" not in (hints["amount"] or "")
