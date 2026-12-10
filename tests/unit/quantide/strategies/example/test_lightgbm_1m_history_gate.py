"""R7: the 1M history gate, explicit ``as_of`` purge and the RankMean fallback.

The monthly strategy must not trade before ``min_history_months`` closed months
exist, must purge labels with an explicit ``as_of`` equal to the decision day,
and must never let a not-yet-fitted model degrade into an alphabetical
tie-break.  Every assertion drives the production ``on_bar`` / ``MonthlyRankModel``.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import polars as pl

from quantide.service.monthly_bars import aggregate_monthly
from quantide.strategies.example import lightgbm_1m as monthly_strategy_module
from quantide.strategies.example._ml_monthly import MonthlyRankModel, month_end_features
from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy, month_series_closed

POOL = ("A", "B", "C", "D")


def _weekdays(start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    days: list[dt.date] = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += dt.timedelta(days=1)
    return tuple(days)


CALENDAR = _weekdays(dt.date(2023, 6, 1), dt.date(2024, 3, 29))
DECISION_DAY = max(day for day in CALENDAR if (day.year, day.month) == (2024, 2))


def _month_ends(days: tuple[dt.date, ...]) -> frozenset[dt.date]:
    last: dict[dt.date, dt.date] = {}
    for day in days:
        last[dt.date(day.year, day.month, 1)] = day
    return frozenset(last.values())


def _frame(days: tuple[dt.date, ...]) -> pl.DataFrame:
    """Deterministic daily bars; every asset trends, with asset-specific drift."""
    rows = []
    for index, day in enumerate(days):
        for asset_index, asset in enumerate(POOL):
            close = 10.0 * (1.0 + 0.001 + 0.0005 * asset_index) ** index
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": close * 0.996,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "volume": 1_000_000.0 + index,
                    "amount": close * (1_000_000.0 + index),
                }
            )
    return pl.DataFrame(rows).sort(["date", "asset"])


class _Broker:
    kind = "bt"
    portfolio_id = "p1"
    positions: dict[str, object] = {}


class _Store:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def seen(self, key: str) -> bool:
        return any(row["key"] == key for row in self.rows)

    def enqueue(self, intent: dict) -> None:
        self.rows.append(intent)

    def due(self, day: dt.date, namespace=None) -> list[dict]:  # noqa: ANN001
        return []

    def complete(self, key: str) -> None:
        self.rows = [row for row in self.rows if row["key"] != key]


class _CalendarStrategy(LightGBM1MStrategy):
    """Pin the synthetic month ends, calendar window and next-session lookup."""

    def __init__(self, *args, calendar: tuple[dt.date, ...], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._test_calendar = tuple(calendar)
        self._test_month_ends = _month_ends(self._test_calendar)

    def _is_month_end(self, day: dt.date) -> bool:
        return day in self._test_month_ends

    def _calendar_days(self, day: dt.date) -> tuple[dt.date, ...]:
        del day
        return self._test_calendar

    def _next_trade_day(self, day: dt.date) -> dt.date | None:
        return next((candidate for candidate in self._test_calendar if candidate > day), None)


def _build(calendar: tuple[dt.date, ...] = CALENDAR, **config):
    frame = _frame(calendar)
    store = _Store()
    base = {"pool": list(POOL), "top_k": 2}
    base.update(config)
    strategy = _CalendarStrategy(
        _Broker(),
        base,
        store=store,
        history_loader=lambda day: frame.filter(pl.col("date") <= day),
        calendar=calendar,
    )
    return strategy, store


def _decide(strategy: LightGBM1MStrategy, day: dt.date = DECISION_DAY) -> None:
    asyncio.run(strategy.on_bar(dt.datetime.combine(day, dt.time(15, 1))))


def test_min_history_months_withholds_the_decision_and_any_order():
    strategy, store = _build(min_history_months=13)

    _decide(strategy)

    assert strategy._decision is not None
    assert strategy._decision["status"] == "awaiting_data"
    assert strategy._decision["waiting_on"] == "min_history_months"
    assert strategy._decision["targets"] == []
    assert strategy._model.ready is False
    assert strategy._last_retrain is None
    assert store.rows == []


def test_a_sufficient_history_trains_and_reaches_a_ready_decision():
    strategy, store = _build(min_history_months=2)

    _decide(strategy)

    assert strategy._decision is not None
    assert strategy._decision["status"] == "ready"
    assert strategy._decision["engine"] == "LightGBM"
    assert strategy._model.ready is True
    assert set(strategy._decision_features) == set(POOL), "whole eligible pool is ranked"
    assert store.rows, "a ready top-2 selection must enqueue the orders that fill it"


def test_large_history_gate_can_fetch_more_than_the_default_window():
    strategy, _ = _build(min_history_months=48)
    assert strategy._history_trading_days() >= 49 * 23


def test_a_short_history_withholds_orders_and_reports_the_training_gap():
    calendar = _weekdays(dt.date(2024, 1, 1), dt.date(2024, 3, 29))
    strategy, store = _build(calendar, min_history_months=2)
    month_end = max(day for day in calendar if (day.year, day.month) == (2024, 2))

    _decide(strategy, month_end)

    assert strategy._decision is not None
    assert strategy._decision["status"] == "awaiting_data"
    assert strategy._decision["waiting_on"] == "training_samples"
    assert strategy._model.ready is False
    assert store.rows == []


def test_monthly_labels_are_purged_with_the_decision_day_as_of(monkeypatch):
    captured: dict[str, object] = {}
    original = monthly_strategy_module.monthly_rank_labels

    def _spy(series, calendar, *, as_of=None):  # noqa: ANN001
        captured["as_of"] = as_of
        captured["calendar"] = calendar
        return original(series, calendar, as_of=as_of)

    monkeypatch.setattr(monthly_strategy_module, "monthly_rank_labels", _spy)
    strategy, _ = _build(min_history_months=2)

    _decide(strategy)

    assert captured["as_of"] == DECISION_DAY
    assert captured["calendar"] == CALENDAR


def test_month_series_closed_counts_only_closed_bars():
    calendar = _weekdays(dt.date(2024, 1, 1), dt.date(2024, 3, 29))
    daily = _frame(calendar)
    aggregated = aggregate_monthly(daily, calendar, as_of=dt.date(2024, 3, 15))

    counts = {asset: month_series_closed(value) for asset, value in aggregated.items()}

    assert counts
    assert set(counts.values()) == {2}, "January and February closed; March is forming"


def test_rank_mean_fallback_orders_by_the_first_feature_not_by_code():
    labels = {dt.date(2024, 1, 1): {"A": 1.0, "B": 0.0}}
    features = {dt.date(2024, 1, 1): {"A": {"momentum": 0.1}, "B": {"momentum": 0.3}}}
    probe = {"A": {"momentum": 0.1}, "B": {"momentum": 0.3}}

    model = MonthlyRankModel()
    model.fit(labels, window=12, features=features)

    assert model.ready is False
    assert model.weights == {}
    assert model.feature_mapping()["engine"] == "RankMean"
    # B has the larger momentum; an alphabetical tie-break would return A, B.
    assert model.rank(probe) == ["B", "A"]


def test_the_monthly_decision_features_come_from_the_month_end_panel():
    calendar = _weekdays(dt.date(2023, 6, 1), dt.date(2024, 3, 29))
    daily = _frame(calendar)
    series = aggregate_monthly(daily, calendar, as_of=DECISION_DAY)

    features = month_end_features(series)

    assert set(features) == set(POOL)
    assert features["D"]["momentum"] > features["A"]["momentum"]
