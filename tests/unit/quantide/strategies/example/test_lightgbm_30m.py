"""``LightGBM30mStrategy``: contract, real ML decisions and T+1 execution."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import polars as pl
import pytest

pytest.importorskip("lightgbm")

from quantide.data.datasets.example_pool import EXAMPLE_POOL_30M
from quantide.strategies.example._ml_intraday import (
    DEFAULT_DAILY_FEATURES,
    MINUTE_FACTOR_IDS,
    build_minute_panel,
    feature_columns,
    training_rows,
)
from quantide.strategies.example._ml_intraday_labels import compute_minute_labels
from quantide.strategies.example.lightgbm_30m import (
    POOL_MAX,
    POOL_MIN,
    REQUIRED_DATASETS_30M,
    LightGBM30mStrategy,
    decision_bars_since,
    session_bars_since,
    slot_index,
)

SLOTS = [
    dt.time(10, 0),
    dt.time(10, 30),
    dt.time(11, 0),
    dt.time(11, 30),
    dt.time(13, 30),
    dt.time(14, 0),
    dt.time(14, 30),
    dt.time(15, 0),
]


class _Broker:
    kind = "bt"
    portfolio_id = "p1"
    _bt_start = dt.date(2024, 1, 2)
    _bt_end = dt.date(2024, 1, 5)

    def __init__(self, positions: dict[str, object] | None = None) -> None:
        self.positions = dict(positions or {})
        self.cash = 1_000_000.0
        self.buy_calls: list[tuple[str, float]] = []
        self.sell_calls: list[tuple[str, float]] = []

    async def buy_amount(self, asset, amount, price=0, order_time=None, **kwargs):
        self.buy_calls.append((asset, float(amount)))
        return SimpleNamespace(trades=[object()])

    async def sell(self, asset, shares, price=0, order_time=None, **kwargs):
        self.sell_calls.append((asset, float(shares)))
        return SimpleNamespace(trades=[object()])


def _assets(count: int = POOL_MIN) -> tuple[str, ...]:
    """Return a pool at the contract's floor so validation stays honest."""
    return tuple(f"{index:06d}.SZ" for index in range(count))


def _pool_bars(assets: tuple[str, ...], days: int = 6) -> pl.DataFrame:
    rows = []
    start = dt.date(2023, 12, 20)
    day = start
    produced = 0
    while produced < days:
        if day.weekday() < 5:
            for index, asset in enumerate(assets):
                base = 10.0 + index
                for slot_index, slot in enumerate(SLOTS):
                    price = base * (1 + 0.004 * slot_index + 0.001 * produced + 0.002 * index)
                    rows.append(
                        {
                            "date": dt.datetime.combine(day, slot),
                            "asset": asset,
                            "open": price,
                            "high": price * 1.001,
                            "low": price * 0.999,
                            "close": price,
                            "volume": 1000.0 + slot_index,
                            "amount": price * (1000.0 + slot_index),
                            "up_limit": price * 1.1,
                            "down_limit": price * 0.9,
                        }
                    )
            produced += 1
        day += dt.timedelta(days=1)
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def _daily_bars(assets: tuple[str, ...], days: int = 30) -> pl.DataFrame:
    rows = []
    start = dt.date(2023, 12, 1)
    day = start
    produced = 0
    while produced < days:
        if day.weekday() < 5:
            for index, asset in enumerate(assets):
                price = 10.0 + index + 0.01 * produced
                rows.append(
                    {
                        "date": day,
                        "asset": asset,
                        "open": price,
                        "high": price * 1.01,
                        "low": price * 0.99,
                        "close": price,
                        "volume": 100_000.0,
                        "amount": price * 100_000.0,
                    }
                )
            produced += 1
        day += dt.timedelta(days=1)
    return pl.DataFrame(rows)


class _PoolStrategy(LightGBM30mStrategy):
    """Strategy whose data loading is pinned to a deterministic local frame."""

    def __init__(self, broker, config, minutes, daily):
        super().__init__(broker, config)
        self._minutes = minutes
        self._daily = daily

    def load_pool_bars(self, tm, *, include_forming_bar=False, data_bar=None):
        del include_forming_bar
        cutoff = data_bar if data_bar is not None else tm
        return self._minutes.filter(pl.col("date") <= cutoff.replace(tzinfo=None))

    def load_daily_bars(self, tm, *, include_forming_bar: bool = False):
        return self._daily


def _strategy(minutes, daily, assets, **overrides):
    config = {
        "pool": list(assets),
        "top_k": 2,
        "train_window_bars": 80,
        "retrain_bars": 8,
        "min_history_bars": 8,
    }
    config.update(overrides)
    broker = _Broker()
    strategy = _PoolStrategy(broker, config, minutes, daily)
    strategy.log = lambda *args, **kwargs: None
    return strategy, broker


def test_contract_declares_30m_and_the_full_dataset_set():
    assert LightGBM30mStrategy.BAR_INTERVAL == "30m"
    assert LightGBM30mStrategy.STRATEGY_ID == "LightGBM30mStrategy"
    assert set(REQUIRED_DATASETS_30M) == {
        "bars:1d",
        "bars:30m",
        "security_list",
        "st_status",
        "limit_price",
        "adj_factor",
    }


def test_default_pool_is_the_example_pool():
    assert tuple(LightGBM30mStrategy.PARAMS["pool"]) == EXAMPLE_POOL_30M
    assert POOL_MIN <= len(EXAMPLE_POOL_30M) <= POOL_MAX


@pytest.mark.parametrize("size", [POOL_MIN - 1, POOL_MAX + 1])
def test_pool_size_outside_the_contract_is_rejected(size):
    assets = tuple(f"{index:06d}.SZ" for index in range(size))
    with pytest.raises(ValueError, match="标的池规模"):
        LightGBM30mStrategy(_Broker(), {"pool": list(assets)})


def test_wrong_interval_override_is_rejected():
    with pytest.raises(ValueError, match="30m"):
        LightGBM30mStrategy(_Broker(), {"bar_interval": "1d"})


def test_session_bar_clock_counts_eight_bars_per_session():
    start = dt.datetime(2024, 1, 2, 10, 0)
    assert session_bars_since(None, start) > 1000
    assert session_bars_since(start, start) == 0
    assert session_bars_since(start, dt.datetime(2024, 1, 2, 11, 0)) == 2
    assert session_bars_since(start, dt.datetime(2024, 1, 3, 10, 0)) == 8


def test_decides_once_per_closed_slot_and_never_on_a_forming_bar():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    strategy, broker = _strategy(minutes, daily, assets)
    days = sorted({value.date() for value in minutes["date"].to_list()})

    for day in days:
        for slot in SLOTS:
            asyncio.run(strategy.on_bar(dt.datetime.combine(day, slot, tzinfo=_tz())))
    decisions = [value for value in [strategy._decision] if value]
    assert decisions
    assert all(value["status"] in {"ready", "empty", "awaiting_data"} for value in decisions)
    assert broker.buy_calls, "the model must actually trade on a trending pool"


def test_top_k_limits_the_target_set():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    strategy, _ = _strategy(minutes, daily, assets, top_k=2)
    last_day = max(value.date() for value in minutes["date"].to_list())
    for slot in SLOTS:
        asyncio.run(strategy.on_bar(dt.datetime.combine(last_day, slot, tzinfo=_tz())))
    assert strategy._decision is not None
    assert len(strategy._decision["targets"]) <= 2


def test_buy_budget_is_capped_by_invest_amount():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    strategy, broker = _strategy(minutes, daily, assets, top_k=3, invest_amount=100_000)
    broker.cash = 1_000_000.0
    ranked = [{"asset": asset} for asset in assets[:3]]
    tm = dt.datetime(2024, 1, 5, 10, 0)
    asyncio.run(strategy._buy_targets(ranked, tm))
    # 1_000_000 * 0.98 / 3 would be 326_666.67; invest_amount is the ceiling.
    assert [amount for _, amount in broker.buy_calls] == [100_000.0] * 3


def test_buy_budget_splits_low_cash_evenly_below_invest_amount():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    strategy, broker = _strategy(minutes, daily, assets, top_k=3, invest_amount=100_000)
    broker.cash = 150_000.0
    ranked = [{"asset": asset} for asset in assets[:3]]
    tm = dt.datetime(2024, 1, 5, 10, 0)
    asyncio.run(strategy._buy_targets(ranked, tm))
    assert [amount for _, amount in broker.buy_calls] == [pytest.approx(49_000.0)] * 3


def test_same_day_lot_is_never_sold():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    strategy, broker = _strategy(minutes, daily, assets)
    # A position bought today: shares exist but avail is zero.
    broker.positions["000000.SZ"] = SimpleNamespace(shares=1000, avail=0)
    last_day = max(value.date() for value in minutes["date"].to_list())
    for slot in SLOTS:
        asyncio.run(strategy.on_bar(dt.datetime.combine(last_day, slot, tzinfo=_tz())))
    sold = {asset for asset, _ in broker.sell_calls}
    assert "000000.SZ" not in sold or broker.sell_calls == []


def test_unlockable_position_outside_targets_is_sold():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    strategy, broker = _strategy(minutes, daily, assets)
    broker.positions["000000.SZ"] = SimpleNamespace(shares=1000, avail=1000)
    last_day = max(value.date() for value in minutes["date"].to_list())
    for slot in SLOTS:
        asyncio.run(strategy.on_bar(dt.datetime.combine(last_day, slot, tzinfo=_tz())))
    assert ("000000.SZ", 1000.0) in broker.sell_calls


def test_missing_pool_data_publishes_awaiting_data():
    assets = _assets()
    empty = pl.DataFrame({"date": [], "asset": []}).with_columns(
        pl.col("date").cast(pl.Datetime("ms"))
    )
    strategy, broker = _strategy(empty, pl.DataFrame(), assets)
    asyncio.run(strategy.on_bar(dt.datetime(2024, 1, 2, 10, 0, tzinfo=_tz())))
    assert strategy._decision is not None
    assert strategy._decision["status"] == "awaiting_data"
    assert broker.buy_calls == []


def test_labels_come_from_the_t_plus_one_contract():
    assets = ("000000.SZ",)
    minutes = _pool_bars(assets, days=3)
    labels = compute_minute_labels(minutes)
    panel = build_minute_panel(minutes, pl.DataFrame())
    assert "label" in panel.columns
    # No label may be derived from a same-day round trip: every matured label's
    # exit bar is on a later session than its signal bar.
    matured = labels.filter(pl.col("label").is_not_null())
    for row in matured.iter_rows(named=True):
        assert row["exit_date"].date() > row["date"].date()


def test_feature_columns_cover_minute_and_previous_day_daily_factors():
    columns = feature_columns()
    assert columns[: len(MINUTE_FACTOR_IDS)] == MINUTE_FACTOR_IDS
    assert all(name.endswith("_d1") for name in columns[len(MINUTE_FACTOR_IDS) :])
    assert len(columns) == len(MINUTE_FACTOR_IDS) + len(DEFAULT_DAILY_FEATURES)


def test_training_is_deterministic_for_the_same_panel():
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    first, _ = _strategy(minutes, daily, assets)
    second, _ = _strategy(minutes, daily, assets)
    last_slot = dt.datetime.combine(
        max(value.date() for value in minutes["date"].to_list()), dt.time(15, 0), tzinfo=_tz()
    )
    asyncio.run(first.on_bar(last_slot))
    asyncio.run(second.on_bar(last_slot))
    assert first._decision["candidates"] == second._decision["candidates"]


def _tz() -> dt.tzinfo:
    return dt.timezone(dt.timedelta(hours=8))


def _write_plugin(directory, filename: str, body: str) -> None:
    import textwrap

    (directory / filename).write_text(textwrap.dedent(body), encoding="utf-8")


def test_n2_preset_with_non_default_and_plugin_daily_factors_runs_without_crashing(
    tmp_path, monkeypatch
):
    """N-2: 30m strategy with non-default 1d builtin + 1d plugin runs and computes *_d1."""
    from quantide.factors import plugins

    _write_plugin(
        tmp_path,
        "ai_daily_hl.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_daily_hl",
            display_name="daily hl",
            compute=lambda panel: (panel["high"] - panel["low"]) / panel["close"],
            required_columns=("high", "low", "close"),
            bar_interval="1d",
            warmup_bars=0,
        )
        """,
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    try:
        assets = _assets()
        minutes = _pool_bars(assets)
        daily = _daily_bars(assets)
        selected = ["m30_open_return", "bias_5", "ai_daily_hl"]
        strategy, _ = _strategy(minutes, daily, assets, features=selected)

        assert strategy.feature_ids == ("m30_open_return", "bias_5_d1", "ai_daily_hl_d1")
        days = sorted({value.date() for value in minutes["date"].to_list()})
        for day in days:
            for slot in SLOTS:
                asyncio.run(strategy.on_bar(dt.datetime.combine(day, slot, tzinfo=_tz())))

        assert strategy._panel is not None
        assert "bias_5_d1" in strategy._panel.columns
        assert "ai_daily_hl_d1" in strategy._panel.columns
        assert "bias_5_d1_z" in strategy._panel.columns
        assert "ai_daily_hl_d1_z" in strategy._panel.columns
        assert strategy._panel["bias_5_d1"].drop_nulls().len() > 0
        assert strategy._panel["ai_daily_hl_d1"].drop_nulls().len() > 0
        assert strategy._model is not None and strategy._model.ready
        assert strategy._model.feature_ids == (
            "m30_open_return_z",
            "bias_5_d1_z",
            "ai_daily_hl_d1_z",
        )
        assert strategy._decision is not None
        assert strategy._decision["status"] in {"ready", "empty"}

        # Minute-only selection must also work without requiring daily columns.
        minute_only, _ = _strategy(
            minutes, daily, assets, features=["m30_open_return", "m30_vwap_dev"]
        )
        assert minute_only.feature_ids == ("m30_open_return", "m30_vwap_dev")
        last_slot = dt.datetime.combine(days[-1], SLOTS[-1], tzinfo=_tz())
        asyncio.run(minute_only.on_bar(last_slot))
        assert minute_only._model is not None and minute_only._model.ready
    finally:
        plugins.clear_plugin_cache()


def test_n2_thirty_minute_plugin_factor_is_computed_as_30m_not_d1(tmp_path, monkeypatch):
    """N-2: 30m plugin factors stay 30m (no _d1 suffix) and survive >5 minute selection."""
    from quantide.factors import plugins

    _write_plugin(
        tmp_path,
        "ai_intraday_ret.py",
        """
        from quantide.factors.plugins import FactorPlugin

        FACTOR_PLUGIN = FactorPlugin(
            factor_id="ai_intraday_ret",
            display_name="intraday ret",
            compute=lambda panel: panel["close"] / panel["open"] - 1.0,
            required_columns=("open", "close"),
            bar_interval="30m",
            warmup_bars=0,
        )
        """,
    )
    monkeypatch.setattr("quantide.config.settings.get_factor_dir", lambda: str(tmp_path))
    plugins.clear_plugin_cache()
    try:
        assets = _assets()
        minutes = _pool_bars(assets)
        daily = _daily_bars(assets)
        selected = [*MINUTE_FACTOR_IDS, "ai_intraday_ret", "ma20_slope"]
        strategy, _ = _strategy(minutes, daily, assets, features=selected)

        assert "ai_intraday_ret" in strategy.feature_ids
        assert "ai_intraday_ret_d1" not in strategy.feature_ids
        assert "ma20_slope_d1" in strategy.feature_ids

        last_day = max(value.date() for value in minutes["date"].to_list())
        asyncio.run(strategy.on_bar(dt.datetime.combine(last_day, SLOTS[-1], tzinfo=_tz())))
        assert strategy._panel is not None
        assert "ai_intraday_ret" in strategy._panel.columns
        assert "ai_intraday_ret_z" in strategy._panel.columns
        assert "ma20_slope_d1_z" in strategy._panel.columns
        assert strategy._panel["ai_intraday_ret"].drop_nulls().len() > 0
        assert strategy._model is not None and strategy._model.ready
        assert set(strategy._model.feature_ids) == {f"{name}_z" for name in strategy.feature_ids}
    finally:
        plugins.clear_plugin_cache()


def test_d39_training_excludes_rows_with_null_or_nan_cross_interval_factors():
    """D-39: rows with null/NaN *_d1 cross-interval factors are excluded, never filled to 0."""
    from quantide.strategies.example._ml_intraday import (
        MIN_TRAINING_ROWS,
        InsufficientMinuteTrainingData,
        MinuteRankModel,
        standardize_panel,
        training_rows,
    )

    assets = _assets(POOL_MIN)
    minutes = _pool_bars(assets, days=5)
    daily = _daily_bars(assets, days=30)
    raw = build_minute_panel(minutes, daily)
    panel = standardize_panel(raw)
    decision_time = max(panel["date"].to_list())
    matured = training_rows(panel, decision_time, train_window_bars=1000)
    assert matured.height >= MIN_TRAINING_ROWS + 15

    # Take exactly 30 valid rows + 10 null + 5 NaN cross-interval rows -> fitted_rows == 30.
    subset = matured.sort(["date", "asset"]).head(MIN_TRAINING_ROWS + 15)
    indexed = subset.with_row_index("_idx")
    corrupted = indexed.with_columns(
        pl.when(pl.col("_idx") < 10)
        .then(None)
        .otherwise(pl.col("rev_5d_shrink_vol_d1"))
        .alias("rev_5d_shrink_vol_d1"),
        pl.when((pl.col("_idx") >= 10) & (pl.col("_idx") < 15))
        .then(float("nan"))
        .otherwise(pl.col("ma20_slope_d1"))
        .alias("ma20_slope_d1"),
    ).drop("_idx")

    filtered = training_rows(corrupted, decision_time, train_window_bars=1000)
    assert filtered.height == MIN_TRAINING_ROWS

    model = MinuteRankModel().fit(corrupted)
    assert model.fitted_rows == MIN_TRAINING_ROWS

    # Removing one more valid row leaves 29 (< MIN_TRAINING_ROWS=30) -> must raise.
    insufficient = corrupted.head(MIN_TRAINING_ROWS + 14)
    with pytest.raises(InsufficientMinuteTrainingData):
        MinuteRankModel().fit(insufficient)


def _timestamped_rows(count: int, per_timestamp: int = 3) -> pl.DataFrame:
    """``count`` distinct 30m timestamps, ``per_timestamp`` assets each, all matured."""
    rows = []
    start = dt.datetime(2024, 1, 2, 10, 0)
    for index in range(count):
        stamp = start + dt.timedelta(minutes=30 * index)
        for asset_index in range(per_timestamp):
            rows.append(
                {
                    "date": stamp,
                    "asset": f"{asset_index:06d}.SZ",
                    "exit_date": stamp + dt.timedelta(days=1),
                    "label": 0.01 * asset_index + 0.001 * index,
                    "f1": float(index),
                }
            )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def test_training_window_counts_distinct_timestamps_not_rows():
    """The window is the last N decision timestamps, each with its whole cross-section."""
    panel = _timestamped_rows(count=6, per_timestamp=3)
    decision_time = dt.datetime(2024, 1, 9, 10, 0)
    window = training_rows(panel, decision_time, train_window_bars=2)
    assert window["date"].n_unique() == 2
    assert window.height == 6  # every asset at both timestamps, not the last 2 rows
    assert sorted(window["date"].unique().to_list()) == [
        dt.datetime(2024, 1, 2, 12, 0),
        dt.datetime(2024, 1, 2, 12, 30),
    ]
    # Deterministic tie ordering: timestamp then asset, whatever the input order.
    shuffled = panel.sample(fraction=1.0, shuffle=True, seed=7)
    reordered = training_rows(shuffled, decision_time, train_window_bars=2)
    assert reordered.equals(window)


def test_training_window_purges_unmatured_labels_before_counting():
    """A label whose exit has not closed is excluded before the timestamp window is cut."""
    panel = _timestamped_rows(count=4, per_timestamp=2).with_columns(
        pl.lit(dt.datetime(2024, 1, 2, 15, 0), dtype=pl.Datetime("ms")).alias("exit_date")
    )
    # The newest timestamp's exit is days away; the other three mature at 15:00.
    panel = panel.with_columns(
        pl.when(pl.col("date") == dt.datetime(2024, 1, 2, 11, 30))
        .then(pl.lit(dt.datetime(2024, 1, 8, 10, 0), dtype=pl.Datetime("ms")))
        .otherwise(pl.col("exit_date"))
        .alias("exit_date")
    )
    decision_time = dt.datetime(2024, 1, 2, 15, 0)
    window = training_rows(panel, decision_time, train_window_bars=2)
    # Only 10:30 and 11:00 are both matured and within the last two timestamps.
    assert window["date"].n_unique() == 2
    assert dt.datetime(2024, 1, 2, 11, 30) not in window["date"].unique().to_list()
    assert window.height == 4


def test_daily_fetch_reaches_past_the_window_for_factor_warmup():
    """The daily fetch must cover ma20_slope's warm-up before the window's first bar."""
    assets = _assets()
    strategy, _ = _strategy(_pool_bars(assets), _daily_bars(assets), assets)
    # Anchor on the earliest fetched minute bar, which can be older than a
    # calendar-day estimate of the bar-count window.
    strategy._earliest_bar = dt.datetime(2023, 11, 1, 10, 0)
    warmup_days = strategy._daily_warmup_days()
    # 25-session warm-up doubled for calendar days plus a holiday margin.
    assert warmup_days >= 2 * 25
    start = strategy._earliest_bar.date() - dt.timedelta(days=warmup_days)
    assert start <= dt.date(2023, 11, 1) - dt.timedelta(days=25)


def test_embargo_parse_defaults_and_clamps():
    """``embargo_bars`` is parsed from config, defaults to PARAMS' 1, never negative."""
    assets = _assets()
    minutes, daily = _pool_bars(assets, days=2), _daily_bars(assets)
    assert LightGBM30mStrategy.PARAMS["embargo_bars"] == 1
    assert _strategy(minutes, daily, assets)[0].embargo_bars == 1
    assert _strategy(minutes, daily, assets, embargo_bars=0)[0].embargo_bars == 0
    assert _strategy(minutes, daily, assets, embargo_bars=2)[0].embargo_bars == 2
    assert _strategy(minutes, daily, assets, embargo_bars=-5)[0].embargo_bars == 0
    assert _strategy(minutes, daily, assets, embargo_bars=0)[0]._history_bars() == (
        _strategy(minutes, daily, assets, embargo_bars=1)[0]._history_bars() - 9
    )


def test_embargo_cutoff_reserves_the_newest_closed_decision_slots():
    """The boundary is the slot just before the most recent ``embargo_bars`` slots."""
    from quantide.strategies.example._ml_intraday_labels import embargo_cutoff

    slots = pl.Series(
        [dt.datetime(2024, 1, 2, 10, 0) + dt.timedelta(minutes=30 * i) for i in range(5)]
    )
    decision = dt.datetime(2024, 1, 2, 12, 0)
    assert embargo_cutoff(slots, decision) == decision  # 0 -> plain purge
    assert embargo_cutoff(slots, decision, 1) == dt.datetime(2024, 1, 2, 11, 30)
    assert embargo_cutoff(slots, decision, 2) == dt.datetime(2024, 1, 2, 11, 0)
    # Fewer closed slots than the gap: nothing has matured far enough yet.
    assert embargo_cutoff(slots, decision, 5) is None
    # Slots after the decision instant are not counted as closed decisions.
    assert embargo_cutoff(slots, dt.datetime(2024, 1, 2, 10, 30), 1) == dt.datetime(
        2024, 1, 2, 10, 0
    )


def _slot_matured_rows(count: int, per_timestamp: int = 2) -> pl.DataFrame:
    """``count`` intraday slots whose label exits on the *next* slot's bar."""
    slots = [dt.datetime(2024, 1, 2, 10, 0) + dt.timedelta(minutes=30 * i) for i in range(count)]
    rows = []
    for index, stamp in enumerate(slots):
        exit_stamp = slots[index + 1] if index + 1 < len(slots) else stamp
        for asset_index in range(per_timestamp):
            rows.append(
                {
                    "date": stamp,
                    "asset": f"{asset_index:06d}.SZ",
                    "exit_date": exit_stamp,
                    "label": 0.01 * asset_index + 0.001 * index,
                    "f1": float(index),
                }
            )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def test_training_rows_embargo_moves_the_exit_cutoff_exactly():
    """``training_rows`` excludes exits inside the gap before cutting the window."""
    panel = _slot_matured_rows(count=6, per_timestamp=2)
    decision_time = dt.datetime(2024, 1, 2, 12, 30)  # the newest closed slot
    slots = [dt.datetime(2024, 1, 2, 10, 0) + dt.timedelta(minutes=30 * i) for i in range(6)]
    full = training_rows(panel, decision_time, train_window_bars=1000)
    one = training_rows(panel, decision_time, train_window_bars=1000, embargo_bars=1)
    two = training_rows(panel, decision_time, train_window_bars=1000, embargo_bars=2)
    # Slots run 10:00..12:30 and each sample exits on the next slot.  Embargo 1
    # puts the exit cutoff on 12:00, dropping the samples exiting at 12:30 (the
    # 12:00 signal) and 12:30 itself; embargo 2 moves the cutoff to 11:30.
    assert full["date"].n_unique() == 6
    assert sorted(one["date"].unique().to_list())[-1] == slots[3]  # 11:30
    assert sorted(two["date"].unique().to_list())[-1] == slots[2]  # 11:00
    assert one.height == 4 * 2 and two.height == 3 * 2
    assert max(one["exit_date"].to_list()) == slots[4]  # the 12:00 bar
    assert max(two["exit_date"].to_list()) == slots[3]  # the 11:30 bar
    # The default keeps today's behaviour bit-for-bit.
    assert training_rows(panel, decision_time, train_window_bars=1000).equals(full)
    # When the gap hides everything, training has no rows (fit raises).
    assert training_rows(panel, decision_time, train_window_bars=1000, embargo_bars=6).is_empty()


def test_strategy_model_records_the_embargo_it_was_trained_with():
    """The retrained model's provenance exposes the configured embargo gap."""
    assets = _assets()
    minutes = _pool_bars(assets)
    daily = _daily_bars(assets)
    for embargo in (0, 1, 2):
        strategy, _ = _strategy(minutes, daily, assets, embargo_bars=embargo, top_k=2)
        last_day = max(value.date() for value in minutes["date"].to_list())
        for slot in SLOTS:
            asyncio.run(strategy.on_bar(dt.datetime.combine(last_day, slot, tzinfo=_tz())))
        model = strategy._model
        assert model is not None and model.ready
        assert model.embargo_bars == embargo
        provenance = model.provenance()
        assert provenance["embargo_bars"] == embargo
        assert provenance["fitted_rows"] == model.fitted_rows
        # An embargo never lets the training window reach the decision slot.
        decision = dt.datetime.combine(last_day, SLOTS[-1])
        assert dt.datetime.fromisoformat(provenance["train_end"]) <= decision


class _WeekdayCalendar:
    """Minimal exchange calendar for cadence tests: Mon–Fri are sessions."""

    def day_shift(self, day, offset):
        step = 1 if offset >= 0 else -1
        remaining = abs(offset)
        while remaining:
            day += dt.timedelta(days=step)
            if day.weekday() < 5:
                remaining -= 1
        while day.weekday() >= 5:
            day += dt.timedelta(days=step)
        return day

    def count_trading_days(self, start, end):
        total = 0
        day = start
        while day <= end:
            if day.weekday() < 5:
                total += 1
            day += dt.timedelta(days=1)
        return total


def test_slot_index_skips_lunch_and_maps_close_minus_n_to_the_closing_slot():
    """Slots are ordinals, not wall-clock halves; 14:57 is the 15:00 slot."""
    assert slot_index(dt.datetime(2024, 1, 2, 10, 0)) == 0
    assert slot_index(dt.datetime(2024, 1, 2, 11, 30)) == 3
    # Lunch is not a decision bar: 11:30 -> 13:30 are adjacent slots.
    assert slot_index(dt.datetime(2024, 1, 2, 13, 30)) == 4
    assert slot_index(dt.datetime(2024, 1, 2, 15, 0)) == 7
    # A close-minus-n forming decision (14:57) belongs to the 15:00 slot, so a
    # final-close replay and a forming decision advance the clock identically.
    assert slot_index(dt.datetime(2024, 1, 2, 14, 57)) == slot_index(dt.datetime(2024, 1, 2, 15, 0))


def test_decision_bars_since_counts_lunch_asone_and_weekends_as_sessions():
    """The retrain clock counts real slots across sessions, not wall-clock time."""
    cal = _WeekdayCalendar()
    # Across the lunch break: one decision bar, not four natural half-hours.
    assert (
        decision_bars_since(dt.datetime(2024, 1, 2, 11, 30), dt.datetime(2024, 1, 2, 13, 30), cal)
        == 1
    )
    # Overnight: Fri 15:00 -> Mon 10:00 is one bar, not 24 calendar-day half-hours.
    assert (
        decision_bars_since(dt.datetime(2024, 1, 5, 15, 0), dt.datetime(2024, 1, 8, 10, 0), cal)
        == 1
    )
    # Same slot on consecutive sessions is eight bars.
    assert (
        decision_bars_since(dt.datetime(2024, 1, 8, 10, 0), dt.datetime(2024, 1, 9, 10, 0), cal)
        == 8
    )
    # A forming 14:57 decision and a final-close 15:00 decision are the same slot.
    assert (
        decision_bars_since(dt.datetime(2024, 1, 8, 14, 30), dt.datetime(2024, 1, 8, 14, 57), cal)
        == 1
    )
    assert (
        decision_bars_since(dt.datetime(2024, 1, 8, 14, 57), dt.datetime(2024, 1, 8, 15, 0), cal)
        == 0
    )


def test_decision_bars_since_handles_a_long_holiday_weekend():
    """A multi-day market closure adds sessions, never raw calendar days."""
    cal = _WeekdayCalendar()

    class _HolidayCalendar(_WeekdayCalendar):
        # Treat 2024-02-12..2024-02-16 (Spring Festival week) as closed.
        closed = {
            dt.date(2024, 2, 12),
            dt.date(2024, 2, 13),
            dt.date(2024, 2, 14),
            dt.date(2024, 2, 15),
            dt.date(2024, 2, 16),
        }

        def day_shift(self, day, offset):
            step = 1 if offset >= 0 else -1
            remaining = abs(offset)
            while remaining:
                day += dt.timedelta(days=step)
                if day.weekday() < 5 and day not in self.closed:
                    remaining -= 1
            while day.weekday() >= 5 or day in self.closed:
                day += dt.timedelta(days=step)
            return day

        def count_trading_days(self, start, end):
            total = 0
            day = start
            while day <= end:
                if day.weekday() < 5 and day not in self.closed:
                    total += 1
                day += dt.timedelta(days=1)
            return total

    holiday = _HolidayCalendar()
    # Fri 2024-02-09 15:00 -> Mon 2024-02-19 10:00: 02-12..02-16 are closed, so
    # 02-19 is the next session and this is one bar. (From Thursday's close it
    # would be 9, because Friday 02-09 is a full session in between.)
    assert (
        decision_bars_since(
            dt.datetime(2024, 2, 9, 15, 0), dt.datetime(2024, 2, 19, 10, 0), holiday
        )
        == 1
    )
    # The naive weekday calendar would overcount the same span; sessions do not.
    assert (
        decision_bars_since(dt.datetime(2024, 2, 9, 15, 0), dt.datetime(2024, 2, 19, 10, 0), cal)
        > 1
    )


def test_retrain_due_fires_at_the_40_bar_boundary_only():
    """The 40-decision-bar threshold is inclusive at 40 and false at 39."""
    cal = _WeekdayCalendar()
    # From Mon 2024-01-08 10:00, 40 bars = five sessions: Mon 2024-01-15 10:00.
    start = dt.datetime(2024, 1, 8, 10, 0)
    assert decision_bars_since(start, dt.datetime(2024, 1, 12, 15, 0), cal) == 39
    assert decision_bars_since(start, dt.datetime(2024, 1, 15, 10, 0), cal) == 40
    assert decision_bars_since(start, dt.datetime(2024, 1, 15, 10, 0), cal) >= 40
    # One slot earlier is still below the threshold.
    assert decision_bars_since(start, dt.datetime(2024, 1, 12, 15, 0), cal) < 40
    # The shipped old rule (calendar days * 8) is wrong across the weekend.
    assert session_bars_since(start, dt.datetime(2024, 1, 15, 10, 0)) == 56
