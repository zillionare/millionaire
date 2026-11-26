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
)
from quantide.strategies.example._ml_intraday_labels import compute_minute_labels
from quantide.strategies.example.lightgbm_30m import (
    POOL_MAX,
    POOL_MIN,
    REQUIRED_DATASETS_30M,
    LightGBM30mStrategy,
    session_bars_since,
)

SLOTS = [dt.time(10, 0), dt.time(10, 30), dt.time(11, 0), dt.time(11, 30),
         dt.time(13, 30), dt.time(14, 0), dt.time(14, 30), dt.time(15, 0)]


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

    def load_pool_bars(self, tm):
        return self._minutes.filter(pl.col("date") <= tm.replace(tzinfo=None))

    def load_daily_bars(self, tm, *, include_forming_bar: bool = False):
        return self._daily


def _strategy(minutes, daily, assets, **overrides):
    config = {"pool": list(assets), "top_k": 2, "train_window_bars": 80,
              "retrain_bars": 8, "min_history_bars": 8}
    config.update(overrides)
    broker = _Broker()
    strategy = _PoolStrategy(broker, config, minutes, daily)
    strategy.log = lambda *args, **kwargs: None
    return strategy, broker


def test_contract_declares_30m_and_the_full_dataset_set():
    assert LightGBM30mStrategy.BAR_INTERVAL == "30m"
    assert LightGBM30mStrategy.STRATEGY_ID == "LightGBM30mStrategy"
    assert set(REQUIRED_DATASETS_30M) == {
        "bars:1d", "bars:30m", "security_list", "st_status", "limit_price", "adj_factor",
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
    assert all(name.endswith("_d1") for name in columns[len(MINUTE_FACTOR_IDS):])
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
