"""FR-6002 / AC-6003: 1M preset factors sampled at month-end close.

The default monthly model keeps the hand-written ``momentum``/``volatility``/
``last_return`` features.  A preset may instead name 1d built-in or user-plugin
factors; those are computed on daily bars and sampled on each month's last
trading day (``CROSS_INTERVAL_SAMPLING["1M"]["1d"] == "month_end_close"``).
Every assertion below drives the real model and the real ``on_bar`` decision.
"""

from __future__ import annotations

import datetime as dt
import math
import textwrap
from pathlib import Path

import polars as pl
import pytest

from quantide.factors import plugins
from quantide.factors.registry import CROSS_INTERVAL_SAMPLING
from quantide.service.backtest_params import default_backtest_params
from quantide.service.factor_presets import save_preset
from quantide.service.strategy_gate import (
    alignment_rules_for,
    feature_intervals,
    selected_features,
)
from quantide.strategies.example._ml_monthly import MONTHLY_FEATURE_IDS, MonthlyRankModel
from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy

START = dt.date(2021, 12, 1)
#: The calendar runs past the decision month: a month is only *proven* closed
#: once a later month's session exists, exactly as the production calendar does.
END = dt.date(2024, 7, 31)
POOL = ("A", "B", "C", "D")


def _weekdays(start: dt.date, end: dt.date) -> tuple[dt.date, ...]:
    days: list[dt.date] = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += dt.timedelta(days=1)
    return tuple(days)


CALENDAR = _weekdays(START, END)


def _month_ends(days: tuple[dt.date, ...]) -> tuple[dt.date, ...]:
    last: dict[dt.date, dt.date] = {}
    for day in days:
        last[dt.date(day.year, day.month, 1)] = day
    return tuple(last.values())


#: Decision month is June 2024; the calendar continues into July so June is a
#: genuine, completed month end rather than the last visible row.
DECISION_MONTH = dt.date(2024, 6, 1)
DECISION_DAY = max(day for day in CALENDAR if (day.year, day.month) == (2024, 6))


def _daily_frame(
    assets: tuple[str, ...] = POOL,
    days: tuple[dt.date, ...] = CALENDAR,
) -> pl.DataFrame:
    rows = []
    for index, day in enumerate(days):
        for asset_index, asset in enumerate(assets):
            drift = 0.0006 + 0.0004 * asset_index
            wave = 0.02 * math.sin(index / 7.0 + asset_index)
            close = 10.0 * (1.0 + drift) ** index * (1.0 + wave)
            open_price = close * (1.0 - 0.004 - 0.001 * asset_index)
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": open_price,
                    "high": max(open_price, close) * 1.01,
                    "low": min(open_price, close) * 0.99,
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

    def due(self, day: dt.date, namespace=None) -> list[dict]:
        return []

    def complete(self, key: str) -> None:
        self.rows = [row for row in self.rows if row["key"] != key]


class _CalendarStrategy(LightGBM1MStrategy):
    """Pin the exchange calendar to the synthetic months under test."""

    def __init__(self, *args, calendar: tuple[dt.date, ...], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._test_calendar = tuple(calendar)
        self._test_month_ends = frozenset(_month_ends(self._test_calendar))

    def _is_month_end(self, day: dt.date) -> bool:
        return day in self._test_month_ends

    def _calendar_days(self, day: dt.date) -> tuple[dt.date, ...]:
        return tuple(
            candidate
            for candidate in self._test_calendar
            if candidate <= day + dt.timedelta(days=40)
        )

    def _next_trade_day(self, day: dt.date) -> dt.date | None:
        return next((candidate for candidate in self._test_calendar if candidate > day), None)


def _strategy(config: dict | None = None, *, frame: pl.DataFrame | None = None):
    bars = _daily_frame() if frame is None else frame
    base = {"pool": list(POOL), "top_k": 2}
    base.update(config or {})
    return _CalendarStrategy(
        _Broker(),
        base,
        store=_Store(),
        history_loader=lambda day: bars.filter(pl.col("date") <= day),
        calendar=CALENDAR,
    )


async def _decide(strategy: LightGBM1MStrategy, day: dt.date = DECISION_DAY) -> None:
    await strategy.on_bar(dt.datetime.combine(day, dt.time(15, 1)))


def test_the_monthly_strategy_declares_feature_selection() -> None:
    assert LightGBM1MStrategy.SUPPORTS_FEATURE_SELECTION is True
    assert LightGBM1MStrategy.DEFAULT_FEATURES == MONTHLY_FEATURE_IDS


def test_validate_preset_rejects_features_for_a_strategy_without_the_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.service import factor_presets

    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    with pytest.raises(ValueError, match="不支持自选因子"):
        save_preset(
            "monthly_ma",
            "Monthly MA",
            ["ma20_slope"],
            strategy_id="MonthlyMAStrategy",
        )


def test_validate_preset_accepts_a_monthly_preset_with_daily_factors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.service import factor_presets

    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path)
    preset = save_preset("m1_bias", "1M bias", ["bias_5"], strategy_id="LightGBM1MStrategy")

    assert preset.bar_interval == "1M"
    assert preset.feature_intervals == {"bias_5": "1d"}
    assert preset.alignment_rule == "month_end_calendar"
    assert CROSS_INTERVAL_SAMPLING["1M"]["1d"] == "month_end_close"


def test_month_end_sampling_uses_the_last_trading_day_close() -> None:
    from quantide.strategies.example._ml_monthly import month_end_factor_features

    # Extend past March: 2024-03-29 is not March's natural last day, so the
    # month only counts as closed once an April session exists.
    days = _weekdays(dt.date(2024, 1, 1), dt.date(2024, 4, 3))
    ends = set(_month_ends(days))
    rows = []
    for day in days:
        for asset in ("A", "B"):
            if day in ends:
                open_price, close_price = (10.0, 11.0) if asset == "A" else (20.0, 18.0)
            else:
                # A mid-month extreme must never be sampled.
                open_price, close_price = 100.0, 1.0
            rows.append(
                {
                    "date": day,
                    "asset": asset,
                    "open": open_price,
                    "high": max(open_price, close_price),
                    "low": min(open_price, close_price),
                    "close": close_price,
                    "volume": 1_000.0,
                    "amount": close_price * 1_000.0,
                }
            )
    frame = pl.DataFrame(rows)

    panel = month_end_factor_features(frame, days, ["intraday_ret"])

    assert set(panel) == {dt.date(2024, 1, 1), dt.date(2024, 2, 1), dt.date(2024, 3, 1)}
    for month in panel:
        assert panel[month]["A"]["intraday_ret"] == pytest.approx(0.1)
        assert panel[month]["B"]["intraday_ret"] == pytest.approx(-0.1)


def test_month_end_sampling_ignores_rows_after_the_sample() -> None:
    from quantide.strategies.example._ml_monthly import month_end_factor_features

    frame = _daily_frame()
    cutoff = dt.date(2024, 3, 29)
    before = month_end_factor_features(frame, CALENDAR, ["bias_5"], as_of=cutoff)

    future = _daily_frame(
        days=_weekdays(cutoff + dt.timedelta(days=1), dt.date(2024, 5, 31))
    ).with_columns(pl.col("close") * 50.0)
    after = month_end_factor_features(
        pl.concat([frame, future]), CALENDAR, ["bias_5"], as_of=cutoff
    )

    assert before == after


def test_completed_month_ends_requires_proof_that_the_month_closed() -> None:
    from quantide.strategies.example._ml_monthly import completed_month_ends

    truncated = _weekdays(dt.date(2024, 1, 1), dt.date(2024, 2, 20))
    completed = completed_month_ends(truncated)
    assert completed[dt.date(2024, 1, 1)] == dt.date(2024, 1, 31)
    # 2024-02-20 is only the last *visible* session: February has not closed.
    assert dt.date(2024, 2, 1) not in completed

    through_natural_end = _weekdays(dt.date(2024, 1, 1), dt.date(2024, 2, 29))
    assert completed_month_ends(through_natural_end)[dt.date(2024, 2, 1)] == dt.date(2024, 2, 29)

    # March 2024's last trading day is the 29th but the month runs to the 31st,
    # so a calendar that stops on the 29th cannot prove March closed.
    weekend_end = _weekdays(dt.date(2024, 3, 1), dt.date(2024, 3, 29))
    assert dt.date(2024, 3, 1) not in completed_month_ends(weekend_end)
    assert completed_month_ends((*weekend_end, dt.date(2024, 4, 1)))[dt.date(2024, 3, 1)] == (
        dt.date(2024, 3, 29)
    )


def test_month_end_sampling_never_uses_a_truncated_calendar_end() -> None:
    from quantide.strategies.example._ml_monthly import month_end_factor_features

    days = _weekdays(dt.date(2024, 1, 1), dt.date(2024, 2, 20))
    frame = _daily_frame(
        assets=("A",),
        days=_weekdays(dt.date(2024, 1, 1), dt.date(2024, 3, 31)),
    )

    panel = month_end_factor_features(frame, days, ["intraday_ret"], as_of=dt.date(2024, 2, 20))

    assert set(panel) == {dt.date(2024, 1, 1)}


def test_a_month_end_decision_trains_and_ranks_on_a_preset_factor() -> None:
    strategy = _strategy({"features": ["bias_5"]})

    assert strategy.feature_ids == ("bias_5",)

    import asyncio

    asyncio.run(_decide(strategy))

    assert strategy._model.ready is True
    assert strategy._model.feature_ids == ("bias_5",)
    assert strategy._model._booster.feature_name_ == ["bias_5"]

    decision = strategy._decision
    assert decision is not None
    assert decision["status"] == "ready"
    assert decision["engine"] == "LightGBM"
    assert decision["feature_source"] == "preset"
    assert decision["feature_ids"] == ["bias_5"]
    assert decision["targets"]

    values = strategy._decision_features
    assert set(values) == set(POOL)
    assert all(math.isfinite(row["bias_5"]) for row in values.values())


def test_no_preset_keeps_the_hand_written_monthly_features() -> None:
    strategy = _strategy()

    assert strategy.feature_ids == MONTHLY_FEATURE_IDS

    import asyncio

    asyncio.run(_decide(strategy))

    assert strategy._model.ready is True
    assert strategy._model.feature_ids == MONTHLY_FEATURE_IDS
    assert strategy._decision is not None
    assert strategy._decision["feature_source"] == "monthly_default"
    assert strategy._decision["feature_ids"] == list(MONTHLY_FEATURE_IDS)
    assert set(strategy._decision_features["A"]) == set(MONTHLY_FEATURE_IDS)


def test_a_real_user_plugin_factor_is_trained_at_month_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.service import factor_presets

    plugin_root = tmp_path / "factors"
    plugin_root.mkdir()
    (plugin_root / "month_gain.py").write_text(
        textwrap.dedent(
            """
            from quantide.factors.plugins import FactorPlugin

            FACTOR_PLUGIN = FactorPlugin(
                factor_id="ai_month_gain",
                display_name="month gain",
                compute=lambda panel: panel["close"] / panel["open"] - 1.0,
                required_columns=("open", "close"),
                formula="close / open - 1",
                principle="real user plugin used by the monthly alignment test",
                example="close/open-1",
            )
            """
        ),
        encoding="utf-8",
    )
    plugins.clear_plugin_cache()
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(plugin_root))
    monkeypatch.setattr(factor_presets, "ensure_app_config_dir", lambda: tmp_path / "config")
    try:
        preset = save_preset(
            "m1_plugin_gain",
            "1M plugin gain",
            ["ai_month_gain"],
            strategy_id="LightGBM1MStrategy",
        )
        config = {**preset.to_config(), "pool": list(POOL), "top_k": 2}
        strategy = _strategy(config)

        assert strategy.feature_ids == ("ai_month_gain",)

        import asyncio

        asyncio.run(_decide(strategy))

        assert strategy._model.ready is True
        assert strategy._model._booster.feature_name_ == ["ai_month_gain"]
        assert strategy._decision is not None
        assert strategy._decision["feature_ids"] == ["ai_month_gain"]
        values = strategy._decision_features
        assert set(values) == set(POOL)
        assert all(math.isfinite(row["ai_month_gain"]) for row in values.values())
    finally:
        plugins.clear_plugin_cache()


def test_the_monthly_gate_reads_the_features_the_strategy_uses() -> None:
    assert selected_features(LightGBM1MStrategy, {}) == MONTHLY_FEATURE_IDS
    assert default_backtest_params(LightGBM1MStrategy)["features"] == list(MONTHLY_FEATURE_IDS)

    selected = selected_features(LightGBM1MStrategy, {"features": ["bias_5"]})
    assert selected == ("bias_5",)
    intervals = feature_intervals(selected)
    assert intervals == {"bias_5": "1d"}
    rules = alignment_rules_for(LightGBM1MStrategy, (), intervals)
    assert rules["alignment_rule"] == "month_end_calendar"


def test_the_monthly_model_trains_on_an_explicit_feature_set() -> None:
    labels: dict[dt.date, dict[str, float]] = {}
    features: dict[dt.date, dict[str, dict[str, float]]] = {}
    for index in range(14):
        month = dt.date(2022 + index // 12, index % 12 + 1, 1)
        labels[month] = {"A": 1.0, "B": 0.0}
        features[month] = {
            "A": {"bias_5": 0.02 * index},
            "B": {"bias_5": -0.01 * index},
        }

    model = MonthlyRankModel(feature_ids=("bias_5",))
    model.fit(labels, window=60, features=features)

    assert model.ready is True
    assert model.feature_mapping()["feature_ids"] == ["bias_5"]
    assert model._booster.feature_name_ == ["bias_5"]
