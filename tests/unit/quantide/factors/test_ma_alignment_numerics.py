"""Exact tie and order-independent cross-sectional moments for the trend-vote factor."""

import datetime as dt
import math
from fractions import Fraction

import polars as pl
import pytest

from quantide.factors.alpha import compute_alpha_features, standardize_features


@pytest.mark.parametrize("scale", [0.25, 1.0, 4.0])
@pytest.mark.parametrize("delta, expected", [(0.0, 0), (0.00000001, 1), (-0.00000001, 0)])
def test_close_equal_to_five_day_mean_casts_no_vote(scale, delta, expected):
    # The last five closes sum to 98.10; the exact mean is the final close, 19.62.
    # Higher earlier prices ensure that neither of the two longer-MA votes is positive.
    closes = [21.0] * 20 + [19.60, 19.60, 19.63, 19.65, 19.62 + delta]
    panel = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(len(closes))],
            "asset": ["A"] * len(closes),
            "volume": [1000.0] * len(closes),
            "adjust": [scale] * len(closes),
            **dict.fromkeys(("open", "high", "low", "close"), closes),
        }
    )
    for history in (panel, panel.tail(20)):
        assert compute_alpha_features(history)["ma_alignment"][-1] == expected / 3


def test_discrete_zscores_use_sample_variance_and_ignore_null_votes():
    # Include a clipped outlier, a null and repeated votes. Reduction order must
    # not move a value across a decision-tree threshold (bitwise equality).
    votes = [0] * 28 + [1, 3]
    mean = Fraction(sum(votes), len(votes))
    sd = math.sqrt(sum((v - mean) ** 2 for v in votes) / (9 * (len(votes) - 1)))
    expected = [max(-3 * sd, min(3 * sd, float((v - mean) / 3))) / (sd + 1e-6) for v in votes]
    df = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 2)] * 31,
            "asset": list(range(31)),
            "ma_alignment": [v / 3 for v in votes] + [None],
        }
    )
    for panel in (df, df.reverse()):
        actual = standardize_features(panel, ["ma_alignment"]).sort("asset")["ma_alignment_z"]
        assert actual.to_list() == [*expected, 0.0]


def test_flat_ma20_cannot_trigger_a_support_bounce():
    first = [1960, 1966, 1969, 1955, 1965]
    middle = [
        1964,
        1963,
        1952,
        1950,
        1957,
        1964,
        1955,
        1960,
        1956,
        1966,
        1968,
        1958,
        1969,
        1951,
        1966,
    ]
    cents = first + middle + first[::-1]
    assert sum(cents[:20]) == sum(cents[-20:])
    close = [v / 100 for v in cents]
    panel = pl.DataFrame(
        {
            "date": [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(25)],
            "asset": ["A"] * 25,
            "volume": [100.0] * 25,
            **dict.fromkeys(("open", "high", "low", "close"), close),
        }
    )
    assert compute_alpha_features(panel)["ma20_support_bounce"][-1] == 0


@pytest.mark.parametrize("ranks", [[1.5 / 4, 1.5 / 4, 3 / 4, None], [0.13, 0.31, 0.89, None]])
def test_rank_zscore_keeps_ties_nulls_and_filtered_percentiles(ranks):
    frame = pl.DataFrame({"date": [1] * 4, "asset": list("ABCD"), "rs_market_rank": ranks})
    clean = [x for x in ranks if x is not None]
    mean = sum(clean) / len(clean)
    sd = math.sqrt(sum((v - mean) ** 2 for v in clean) / (len(clean) - 1))
    expected = [(v - mean) / (sd + 1e-6) if v is not None else 0.0 for v in ranks]
    for panel in (frame, frame.reverse()):
        values = standardize_features(panel, ["rs_market_rank"]).sort("asset")["rs_market_rank_z"]
        assert values.to_list() == pytest.approx(expected, abs=1e-15)


def test_discrete_zscores_are_zero_with_no_cross_sectional_variation():
    df = pl.DataFrame(
        {
            "date": [1, 1, 2, 2, 3, 3],
            "asset": ["A", "B"] * 3,
            "ma_alignment": [None, None, 1 / 3, None, 1.0, 1.0],
        }
    )
    assert standardize_features(df, ["ma_alignment"])["ma_alignment_z"].to_list() == [0.0] * 6
