"""30 分钟短线择时：真实均线金叉/死叉产生买卖。"""

from __future__ import annotations

import asyncio
import datetime

import polars as pl
import pytest

pytest.importorskip("lightgbm")

from quantide.core.enums import FrameType
from quantide.strategies.example.ml_30m_smoke import LightGBM30mSmokeStrategy


class _FakeBroker:
    def __init__(self, closes: list[float], positions: dict[str, object] | None = None) -> None:
        self._closes = closes
        self.positions = dict(positions or {})
        self.buy_calls: list[tuple[str, float, dict[str, object]]] = []
        self.sell_calls: list[tuple[str, float, dict[str, object]]] = []

    def get_history(
        self,
        asset: str,
        count: int,
        end_dt: datetime.datetime | None = None,
        frame_type: FrameType | str = FrameType.DAY,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame:
        closes = self._closes[-count:]
        return pl.DataFrame(
            {
                "date": [
                    datetime.datetime(2024, 1, 2, 10, 0) + datetime.timedelta(minutes=30 * index)
                    for index in range(len(closes))
                ],
                "close": closes,
            }
        )

    async def buy_amount(self, asset: str, amount: float, **kwargs: object):
        self.buy_calls.append((asset, float(amount), kwargs))
        return object()

    async def sell(self, asset: str, shares: float, **kwargs: object):
        self.sell_calls.append((asset, float(shares), kwargs))
        return object()


class _Position:
    def __init__(self, shares: float, avail: float) -> None:
        self.shares = shares
        self.avail = avail


class _SharesOnly:
    """极简测试桩：完全没有 avail 属性。"""

    def __init__(self, shares: float) -> None:
        self.shares = shares


def _strategy(broker: _FakeBroker, **overrides: object) -> LightGBM30mSmokeStrategy:
    config = {"symbols": ["000001.SZ"], "fast": 2, "slow": 4, "invest": 100_000}
    config.update(overrides)
    strategy = LightGBM30mSmokeStrategy(broker, config)
    strategy.log = lambda *args, **kwargs: None
    return strategy


def test_bullish_cross_buys_with_configured_investment() -> None:
    broker = _FakeBroker([10.0, 10.0, 10.0, 10.0, 10.0, 12.0])
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 15, 0)))

    assert strategy.completed_bars == 1
    assert isinstance(strategy.last_score, float)
    assert [call[0] for call in broker.buy_calls] == ["000001.SZ"]
    assert broker.buy_calls[0][1] == pytest.approx(100_000.0)
    assert broker.sell_calls == []


def test_bearish_cross_sells_available_position() -> None:
    broker = _FakeBroker(
        [10.0, 10.0, 10.0, 12.0, 13.0, 8.0],
        positions={"000001.SZ": _Position(shares=500, avail=500)},
    )
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 15, 0)))

    assert broker.buy_calls == []
    assert broker.sell_calls[0][0] == "000001.SZ"
    assert broker.sell_calls[0][1] == pytest.approx(500)


def test_flat_prices_complete_bars_without_orders() -> None:
    """有有效分钟数据但没有金叉/死叉时，回测应正常结束且不产生交易。"""
    broker = _FakeBroker([10.0] * 8)
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 15, 0)))

    assert strategy.completed_bars == 1
    assert isinstance(strategy.last_score, float)
    assert broker.buy_calls == []
    assert broker.sell_calls == []


def test_same_day_buy_is_not_sold_before_t_plus_one() -> None:
    """同日买入的 30m 仓位在 T+1 解锁前，死叉也不能卖出。"""
    broker = _FakeBroker([10.0, 10.0, 10.0, 10.0, 10.0, 12.0])
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 10, 0)))
    assert [call[0] for call in broker.buy_calls] == ["000001.SZ"]

    # 下一根 bar 成交后，当日可卖数量仍为 0。
    broker.positions["000001.SZ"] = _Position(shares=1000, avail=0)
    broker._closes = [10.0, 10.0, 10.0, 12.0, 13.0, 8.0]
    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 10, 30)))

    assert broker.sell_calls == []


def test_next_day_available_position_sells_on_death_cross() -> None:
    """跨日后 avail > 0，死叉正常卖出可卖数量。"""
    broker = _FakeBroker(
        [10.0, 10.0, 10.0, 12.0, 13.0, 8.0],
        positions={"000001.SZ": _Position(shares=1000, avail=1000)},
    )
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 3, 10, 0)))

    assert broker.buy_calls == []
    assert len(broker.sell_calls) == 1
    assert broker.sell_calls[0][1] == pytest.approx(1000)


def test_position_without_avail_attribute_falls_back_to_shares() -> None:
    """只有完全没有 avail 属性的极简测试桩才回退到 shares。"""
    broker = _FakeBroker(
        [10.0, 10.0, 10.0, 12.0, 13.0, 8.0],
        positions={"000001.SZ": _SharesOnly(shares=500)},
    )
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 3, 10, 0)))

    assert len(broker.sell_calls) == 1
    assert broker.sell_calls[0][1] == pytest.approx(500)


def test_pending_order_blocks_duplicate_order_before_flush() -> None:
    """next_open 队列里已有该标的的订单时，本根 bar 不再重复挂单。"""
    broker = _FakeBroker([10.0, 10.0, 10.0, 10.0, 10.0, 12.0])
    broker.pending = [("buy_amount", ("000001.SZ", 100_000.0), {})]  # type: ignore[attr-defined]
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 10, 0)))

    assert broker.buy_calls == []
    assert broker.sell_calls == []


def test_pending_order_for_other_asset_does_not_block() -> None:
    """队列里的其它标的订单不影响当前标的。"""
    broker = _FakeBroker([10.0, 10.0, 10.0, 10.0, 10.0, 12.0])
    broker.pending = [("buy_amount", ("600000.SH", 100_000.0), {})]  # type: ignore[attr-defined]
    strategy = _strategy(broker)

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 10, 0)))

    assert [call[0] for call in broker.buy_calls] == ["000001.SZ"]


def test_next_open_proxy_pending_guard_prevents_duplicate_orders() -> None:
    """真实 next_open 代理队列：flush 前同一标的只保留一笔待执行订单。"""
    from quantide.service.runner import _BacktestNextOpenBrokerProxy

    inner = _FakeBroker([10.0, 10.0, 10.0, 10.0, 10.0, 12.0])
    proxy = _BacktestNextOpenBrokerProxy(inner, mark_next_open=True)
    strategy = _strategy(proxy)  # type: ignore[arg-type]

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 10, 0)))
    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 10, 30)))

    assert len(proxy.pending) == 1
    assert inner.buy_calls == []


def test_forming_bar_is_never_requested() -> None:
    broker = _FakeBroker([10.0, 10.0, 10.0, 10.0, 10.0, 12.0])
    strategy = _strategy(broker)
    seen: list[bool] = []

    original = broker.get_history

    def _spy(*args, **kwargs):
        seen.append(bool(kwargs.get("include_forming_bar")))
        return original(*args, **kwargs)

    broker.get_history = _spy  # type: ignore[method-assign]

    asyncio.run(strategy.on_bar(datetime.datetime(2024, 1, 2, 15, 0)))

    assert seen == [False]


def test_declares_fixed_30m_contract_and_defaults() -> None:
    broker = _FakeBroker([10.0, 10.0])
    strategy = _strategy(broker)

    assert strategy.BAR_INTERVAL == "30m"
    assert strategy.STRATEGY_ID == "LightGBM30mSmokeStrategy"
    assert strategy.DISPLAY_NAME == "30 分钟短线择时"
    assert strategy.config["fill_mode"] == "next_open"
    assert strategy.config["slippage"] == pytest.approx(0.001)
