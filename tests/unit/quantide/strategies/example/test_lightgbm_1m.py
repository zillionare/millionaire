"""LightGBM1MStrategy contract: interval, params, declarations and rebalance."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from quantide.core.strategy_discovery import StrategyDiscovery
from quantide.strategies.example.lightgbm_1m import LightGBM1MStrategy


class _Broker:
    kind = "bt"
    portfolio_id = "p1"

    def __init__(self, shares: dict[str, int] | None = None) -> None:
        # ``position_shares`` reads ``broker.positions`` as an asset -> position map.
        self.positions = {
            asset: SimpleNamespace(asset=asset, shares=count)
            for asset, count in (shares or {}).items()
        }


class _FixedDateStrategy(LightGBM1MStrategy):
    """Strategy with the next-trading-day lookup pinned for deterministic tests."""

    def _next_trade_day(self, day: dt.date) -> dt.date | None:
        del day
        return dt.date(2024, 2, 1)


class _Store:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def seen(self, key: str) -> bool:
        return any(row["key"] == key for row in self.rows)

    def enqueue(self, intent: dict) -> None:
        self.rows.append(intent)

    def due(self, day, namespace=None):
        return []

    def complete(self, key: str) -> None:
        self.rows = [row for row in self.rows if row["key"] != key]


def _strategy(**config):
    base = {"pool": ["600519.SH", "000001.SZ"], "top_k": 1}
    base.update(config)
    return LightGBM1MStrategy(_Broker(), base, store=_Store())


def test_identity_matches_the_contract():
    assert LightGBM1MStrategy.STRATEGY_ID == "LightGBM1MStrategy"
    assert LightGBM1MStrategy.BAR_INTERVAL == "1M"


def test_required_datasets_are_declared():
    assert LightGBM1MStrategy.REQUIRED_DATASETS == (
        "bars:1d",
        "security_list",
        "st_status",
        "limit_price",
        "adj_factor",
    )


def test_wrong_interval_is_rejected():
    with pytest.raises(ValueError, match="1M"):
        LightGBM1MStrategy(_Broker(), {"bar_interval": "1d"}, store=_Store())


def test_top_k_and_pool_are_normalised():
    strategy = _strategy(top_k=0, pool=["600519.SH"])
    assert strategy.top_k == 1
    assert strategy.pool == ("600519.SH",)


def test_default_config_is_a_copy():
    config = LightGBM1MStrategy.default_config()
    config["top_k"] = 99
    assert LightGBM1MStrategy.PARAMS["top_k"] != 99


def test_namespace_is_stable_for_same_params():
    first = _strategy()
    second = _strategy()
    assert first.namespace == second.namespace


def test_namespace_changes_with_top_k():
    assert _strategy().namespace != _strategy(top_k=2).namespace


def test_strategy_is_discovered_as_builtin():
    result = StrategyDiscovery.discover_builtin()
    ids = {meta.strategy_id.rsplit(".", 1)[-1] for meta in result.strategies}
    assert {"LightGBM1DStrategy", "LightGBM30mStrategy", "LightGBM1MStrategy"} <= ids


def _fixed_strategy(broker: _Broker | None = None, **config):
    base = {"pool": ["600519.SH", "000001.SZ"], "top_k": 1}
    base.update(config)
    store = _Store()
    strategy = _FixedDateStrategy(broker or _Broker(), base, store=store)
    return strategy, store


@pytest.mark.asyncio
async def test_rebalance_sells_holdings_outside_targets():
    strategy, store = _fixed_strategy(_Broker({"000001.SZ": 100}))
    await strategy._rebalance(dt.date(2024, 1, 31), ["600519.SH"])
    directions = {(row["asset"], row["direction"]) for row in store.rows}
    assert ("000001.SZ", "sell") in directions


@pytest.mark.asyncio
async def test_rebalance_buys_new_targets():
    strategy, store = _fixed_strategy()
    await strategy._rebalance(dt.date(2024, 1, 31), ["600519.SH"])
    buys = [row for row in store.rows if row["direction"] == "buy"]
    assert [row["asset"] for row in buys] == ["600519.SH"]
    assert buys[0]["execute_date"] == "2024-02-01"
