"""Hand-calculated oracles for the monthly rank label and features.

Expected values are written out by hand; the tests never derive them by calling
the production label function.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from quantide.strategies.example._ml_monthly import (
    MonthlyRankModel,
    month_end_features,
    monthly_rank_labels,
)

#: Four months of first-open prices for three assets. Month 1 is the signal
#: month; months 2 and 3 are the entry and exit months.
FIRST_OPENS = {
    "2024-01": {"A": 10.0, "B": 10.0, "C": 20.0},
    "2024-02": {"A": 11.0, "B": 10.5, "C": 18.0},
    "2024-03": {"A": 12.1, "B": 10.0, "C": 18.9},
    "2024-04": {"A": 13.0, "B": 11.0, "C": 19.0},
}
MONTHS = ["2024-01", "2024-02", "2024-03", "2024-04"]

#: Entry month 2024-02 -> exit month 2024-03 per asset, computed by hand:
#: A: 12.1 / 11.0 - 1 = 0.1 ; B: 10.0 / 10.5 - 1 = -0.047619... ; C: 18.9 / 18.0 - 1 = 0.05
#: Ranks (ascending, normalised to [0, 1]): B=0.0, C=0.5, A=1.0
EXPECTED_RANK_2024_01 = {"B": 0.0, "C": 0.5, "A": 1.0}


def _bar(month: str, open_price: float, close_price: float, closed: bool = True):
    year, month_number = (int(part) for part in month.split("-"))
    return SimpleNamespace(
        month=dt.date(year, month_number, 1),
        open=open_price,
        close=close_price,
        closed=closed,
    )


def _series() -> dict[str, object]:
    series = {}
    for asset in ("A", "B", "C"):
        bars = []
        for index, month in enumerate(MONTHS):
            open_price = FIRST_OPENS[month][asset]
            close_price = open_price * 1.01
            bars.append(_bar(month, open_price, close_price))
            del index
        series[asset] = SimpleNamespace(closed=tuple(bars), forming=(), incomplete=())
    return series


def test_rank_label_matches_hand_calculation():
    labels = monthly_rank_labels(_series(), calendar=())
    signal_month = dt.date(2024, 1, 1)
    assert signal_month in labels
    actual = labels[signal_month]
    for asset, expected in EXPECTED_RANK_2024_01.items():
        assert actual[asset] == pytest.approx(expected)


def test_rank_label_is_normalised_between_zero_and_one():
    labels = monthly_rank_labels(_series(), calendar=())
    for ranks in labels.values():
        assert min(ranks.values()) >= 0.0
        assert max(ranks.values()) <= 1.0


def test_purge_excludes_unmatured_exit_months():
    # As of 2024-02, the exit month (2024-03) is not yet known: no labels at all.
    labels = monthly_rank_labels(_series(), calendar=(), as_of=dt.date(2024, 2, 29))
    assert labels == {}


def test_four_closed_months_produce_two_labels():
    # Signal months 2024-01 (entry 02, exit 03) and 2024-02 (entry 03, exit 04).
    labels = monthly_rank_labels(_series(), calendar=())
    assert list(labels) == [dt.date(2024, 1, 1), dt.date(2024, 2, 1)]


def test_purge_includes_months_whose_exit_is_known():
    labels = monthly_rank_labels(_series(), calendar=(), as_of=dt.date(2024, 3, 31))
    assert dt.date(2024, 1, 1) in labels


def test_too_few_closed_months_produce_no_label():
    # A label needs three months (signal, entry, exit); two closed months is
    # not enough, so the residual window yields nothing.
    series = _series()
    trimmed = {
        asset: SimpleNamespace(closed=tuple(value.closed[:2]), forming=(), incomplete=())
        for asset, value in series.items()
    }
    assert monthly_rank_labels(trimmed, calendar=()) == {}


def test_forming_month_never_contributes_a_label():
    # Move the last closed month into `forming`: only two closed months remain.
    series = {}
    for asset, value in _series().items():
        series[asset] = SimpleNamespace(
            closed=tuple(value.closed[:2]),
            forming=(value.closed[2], value.closed[3]),
            incomplete=(),
        )
    assert monthly_rank_labels(series, calendar=()) == {}


def test_average_rank_handles_ties():
    # Two assets with identical returns share the average rank.
    series = {}
    for asset, price in (("A", 10.0), ("B", 10.0)):
        series[asset] = SimpleNamespace(
            closed=(
                _bar("2024-01", price, price),
                _bar("2024-02", 11.0, 11.0),
                _bar("2024-03", 12.1, 12.1),
            ),
            forming=(),
            incomplete=(),
        )
    labels = monthly_rank_labels(series, calendar=())
    ranks = labels[dt.date(2024, 1, 1)]
    assert ranks["A"] == pytest.approx(ranks["B"])


def test_month_end_features_use_closed_bars_only():
    features = month_end_features(_series())
    assert set(features) == {"A", "B", "C"}
    # A rises every month, so its momentum is positive; B falls at the end.
    assert features["A"]["momentum"] > 0
    assert features["A"]["volatility"] >= 0


def test_month_end_features_skip_assets_with_one_month():
    series = {"A": SimpleNamespace(closed=(_bar("2024-01", 10.0, 10.0),))}
    assert month_end_features(series) == {}


def test_model_ranks_by_momentum_before_training():
    features = {"A": {"momentum": 0.3}, "B": {"momentum": 0.1}, "C": {"momentum": 0.2}}
    ranking = MonthlyRankModel().rank(features)
    assert ranking == ["A", "C", "B"]


def test_model_is_deterministic_after_fit():
    labels = {dt.date(2024, 1, 1): {"A": 1.0, "B": 0.0, "C": 0.5}}
    first, second = MonthlyRankModel(), MonthlyRankModel()
    first.fit(labels, window=12)
    second.fit(labels, window=12)
    features = {"A": {"momentum": 0.3}, "B": {"momentum": 0.1}, "C": {"momentum": 0.2}}
    assert first.rank(features) == second.rank(features)
    assert first.fitted_months == 1


def _long_series(drift: float, months: int = 30) -> object:
    bars = []
    for index in range(months):
        year = 2022 + index // 12
        month = index % 12 + 1
        price = 10.0 * (1 + drift * index)
        bars.append(_bar(f"{year}-{month:02d}", price, price * 1.01))
    return SimpleNamespace(closed=tuple(bars), forming=(), incomplete=())


def test_lightgbm_fits_when_a_feature_panel_is_supplied():
    from quantide.strategies.example._ml_monthly import monthly_feature_panel

    series = {
        "A": _long_series(0.02),
        "B": _long_series(0.01),
        "C": _long_series(0.005),
    }
    labels = monthly_rank_labels(series, calendar=())
    features = monthly_feature_panel(series, list(labels))
    model = MonthlyRankModel()
    model.fit(labels, window=60, features=features)
    mapping = model.feature_mapping()
    assert mapping["engine"] == "LightGBM"
    assert mapping["feature_ids"] == ["momentum", "volatility", "last_return"]
    assert mapping["train_start"] and mapping["train_end"]


def test_feature_panel_is_causal_per_signal_month():
    from quantide.strategies.example._ml_monthly import monthly_feature_panel

    series = {"A": _long_series(0.02), "B": _long_series(0.005)}
    labels = monthly_rank_labels(series, calendar=())
    months = sorted(labels)
    panel = monthly_feature_panel(series, months)
    # A signal month only sees the bars that had closed by then, so momentum is
    # computed over a shorter window early on and a longer one later.
    assert set(panel) == set(months)
    first, last = months[0], months[-1]
    assert first in panel and last in panel
    # The earliest signal month has only the first two bars closed, so momentum
    # is not defined yet; the last signal month has a full trailing window.
    assert panel[first] == {}
    assert panel[last]["A"]["momentum"] > panel[last]["B"]["momentum"]


def test_lightgbm_monthly_ranking_is_deterministic():
    from quantide.strategies.example._ml_monthly import monthly_feature_panel

    series = {
        "A": _long_series(0.02),
        "B": _long_series(0.01),
        "C": _long_series(0.005),
    }
    labels = monthly_rank_labels(series, calendar=())
    features = monthly_feature_panel(series, list(labels))
    first, second = MonthlyRankModel(), MonthlyRankModel()
    first.fit(labels, window=60, features=features)
    second.fit(labels, window=60, features=features)
    probe = {
        "A": {"momentum": 0.3, "volatility": 0.1, "last_return": 0.02},
        "B": {"momentum": 0.1, "volatility": 0.05, "last_return": 0.01},
        "C": {"momentum": 0.2, "volatility": 0.08, "last_return": 0.0},
    }
    assert first.rank(probe) == second.rank(probe)


def test_too_few_rows_fall_back_to_rank_mean_not_a_crash():
    labels = {dt.date(2024, 1, 1): {"A": 1.0, "B": 0.0, "C": 0.5}}
    features = {dt.date(2024, 1, 1): {"A": {"momentum": 0.1}, "B": {"momentum": 0.2}}}
    model = MonthlyRankModel()
    model.fit(labels, window=12, features=features)
    assert model.feature_mapping()["engine"] == "RankMean"
