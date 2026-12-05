"""AC-6013 slice: slippage fill prices round to the A-share 0.01 tick.

The defect this pins: a raw ``price * (1 + slippage)`` rounded to four decimals
prints 10.521 on a buy and 10.479 on a sell, neither of which is a legal
A-share price.  Both the backtest broker and the paper matcher must instead
produce 10.53 and 10.47 for the same input.

The expected values are written as literals by hand; nothing here derives them
from the implementation under test.
"""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace

import polars as pl
import pytest

from quantide.config.settings import DEFAULT_TIMEZONE
from quantide.core.domain import QuoteSnapshot
from quantide.data.models import Position
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.sim_broker import PaperBroker

ASSET = "000001.SZ"
DAY = datetime.date(2024, 1, 2)
CFG = SimpleNamespace(TIMEZONE=DEFAULT_TIMEZONE)


def _dt(hour: int, minute: int = 0) -> datetime.datetime:
    value = datetime.datetime.combine(DAY, datetime.time(hour, minute))
    if hasattr(CFG.TIMEZONE, "localize"):
        return CFG.TIMEZONE.localize(value)
    return value.replace(tzinfo=CFG.TIMEZONE)


class _Feed:
    """Daily bar feed with one session and wide legal limits.

    The defaults keep the original 10.50 / [9.0, 11.0] session; the parameters
    let a matrix case set its own base price and daily limits while still going
    through the real ``BacktestBroker`` matcher.
    """

    def __init__(
        self, open_: float = 10.50, close: float | None = None, up: float = 11.0, down: float = 9.0
    ) -> None:
        close = open_ if close is None else close
        self.up_limit = up
        self.down_limit = down
        self.match_data = pl.DataFrame(
            {
                "date": [DAY],
                "open": [open_],
                "close": [close],
                "up_limit": [up],
                "down_limit": [down],
            }
        )

    def get_price_for_match(self, asset, tm):
        return self.match_data

    def get_trade_price_limits(self, asset, dt):
        return self.down_limit, self.up_limit

    def get_close_factor(self, assets, start, end):
        return pl.DataFrame(
            [], schema={"dt": pl.Date, "asset": pl.Utf8, "close": pl.Float64, "factor": pl.Float64}
        )

    def get_close_adjust_factor(self, assets, start, end):
        return self.get_close_factor(assets, start, end)


def test_shared_rule_distinguishes_ceil_floor_and_nearest() -> None:
    """10.50 ± 0.2% is 10.521: buy 10.53, sell 10.47, nearest would be 10.52."""
    from quantide.core.enums import OrderSide
    from quantide.service.fill_pricing import slipped_fill_price

    assert slipped_fill_price(10.50, OrderSide.BUY, 0.002) == 10.53
    assert slipped_fill_price(10.50, OrderSide.SELL, 0.002) == 10.47


def test_shared_rule_keeps_an_exact_tick_price_despite_float_noise() -> None:
    """10.00 × 1.001 is 10.01 exactly; binary float would ceil it to 10.02."""
    from quantide.core.enums import OrderSide
    from quantide.service.fill_pricing import slipped_fill_price

    assert 10.0 * 1.001 < 10.01  # the float artefact this rule must not follow
    assert slipped_fill_price(10.0, OrderSide.BUY, 0.001) == 10.01
    assert slipped_fill_price(10.0, OrderSide.SELL, 0.001) == 9.99
    assert slipped_fill_price(10.50, OrderSide.BUY, 0.0) == 10.50
    assert slipped_fill_price(10.50, OrderSide.SELL, 0.0) == 10.50


def test_backtest_broker_rounds_slipped_buy_and_sell_to_the_tick(calendar) -> None:
    """Real backtest fills: 10.50 ± 0.2% must print 10.53 / 10.47, not 10.521 / 10.479."""
    db.init(":memory:")
    broker = BacktestBroker(
        bt_start=DAY,
        bt_end=datetime.date(2024, 1, 10),
        portfolio_id="ac6013-backtest",
        data_feed=_Feed(),
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        slippage=0.002,
    )

    buy = asyncio.run(broker.buy(ASSET, 100, 0, _dt(9, 30)))
    assert buy.trades[0].price == 10.53

    broker._positions[ASSET] = Position(
        portfolio_id="ac6013-backtest",
        dt=datetime.date(2024, 1, 1),
        asset=ASSET,
        shares=100,
        price=10.50,
        avail=100,
        mv=1050.0,
        profit=0.0,
    )
    sell = asyncio.run(broker.sell(ASSET, 100, 0, _dt(9, 30)))
    assert sell.trades[0].price == 10.47


def test_backtest_broker_does_not_move_an_exact_tick_price(calendar) -> None:
    """A 10.00 base with 0.1% slippage is exactly 10.01 / 9.99 and must stay there."""
    db.init(":memory:")
    feed = _Feed()
    feed.match_data = feed.match_data.with_columns(
        pl.lit(10.0).alias("open"), pl.lit(10.0).alias("close")
    )
    broker = BacktestBroker(
        bt_start=DAY,
        bt_end=datetime.date(2024, 1, 10),
        portfolio_id="ac6013-backtest-tick",
        data_feed=feed,
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        slippage=0.001,
    )

    buy = asyncio.run(broker.buy(ASSET, 100, 0, _dt(9, 30)))
    assert buy.trades[0].price == 10.01

    broker._positions[ASSET] = Position(
        portfolio_id="ac6013-backtest-tick",
        dt=datetime.date(2024, 1, 1),
        asset=ASSET,
        shares=100,
        price=10.0,
        avail=100,
        mv=1000.0,
        profit=0.0,
    )
    sell = asyncio.run(broker.sell(ASSET, 100, 0, _dt(9, 30)))
    assert sell.trades[0].price == 9.99


def test_backtest_limit_bound_is_not_breached_by_tick_rounding(calendar) -> None:
    """A fixed buy limit at 10.52 must clamp the tick-rounded 10.53 back to 10.52."""
    db.init(":memory:")
    broker = BacktestBroker(
        bt_start=DAY,
        bt_end=datetime.date(2024, 1, 10),
        portfolio_id="ac6013-limit-buy",
        data_feed=_Feed(),
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        slippage=0.002,
    )

    buy = asyncio.run(broker.buy(ASSET, 100, 10.52, _dt(9, 30)))
    assert buy.trades[0].price == 10.52

    broker._positions[ASSET] = Position(
        portfolio_id="ac6013-limit-buy",
        dt=datetime.date(2024, 1, 1),
        asset=ASSET,
        shares=100,
        price=10.50,
        avail=100,
        mv=1050.0,
        profit=0.0,
    )
    sell = asyncio.run(broker.sell(ASSET, 100, 10.48, _dt(9, 30)))
    assert sell.trades[0].price == 10.48


class _MarketData:
    def __init__(self) -> None:
        self._quotes: dict[str, QuoteSnapshot] = {}

    def set_quote(self, price: float) -> None:
        self._quotes[ASSET] = QuoteSnapshot(
            symbol=ASSET,
            price=price,
            volume=10_000,
            ts=datetime.datetime(2024, 6, 3, 9, 30),
        )

    def snapshot(self, symbols):
        return {symbol: self._quotes[symbol] for symbol in symbols if symbol in self._quotes}


async def _publish(broker: PaperBroker, price: float, up: float = 11.0, down: float = 9.0) -> None:
    market_data = broker._market_data
    if isinstance(market_data, _MarketData):
        market_data.set_quote(price)
    broker._on_limit_update({ASSET: {"up": up, "down": down}})
    broker._on_quote_update({ASSET: {"lastPrice": price, "volume": 10_000}})
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_paper_matching_rounds_slipped_buy_and_sell_to_the_tick() -> None:
    """Real paper fills: same quote and slippage, same 10.53 / 10.47."""
    db.init(":memory:")
    broker = PaperBroker(
        portfolio_id="ac6013-paper",
        principal=1_000_000,
        market_data=_MarketData(),  # type: ignore[arg-type]
        slippage=0.002,
    )

    buy_task = asyncio.create_task(broker.buy(ASSET, 100, price=10.60, timeout=1.0))
    await asyncio.sleep(0)
    await _publish(broker, 10.50)
    buy = await buy_task
    assert buy.trades[0].price == 10.53

    broker.settle_t1()
    sell_task = asyncio.create_task(broker.sell(ASSET, 100, price=10.40, timeout=1.0))
    await asyncio.sleep(0)
    await _publish(broker, 10.50)
    sell = await sell_task
    assert sell.trades[0].price == 10.47


@pytest.mark.asyncio
async def test_paper_matching_does_not_move_an_exact_tick_price() -> None:
    """Paper: quote 10.00 with 0.1% slippage fills at exactly 10.01 / 9.99."""
    db.init(":memory:")
    broker = PaperBroker(
        portfolio_id="ac6013-paper-tick",
        principal=1_000_000,
        market_data=_MarketData(),  # type: ignore[arg-type]
        slippage=0.001,
    )

    buy_task = asyncio.create_task(broker.buy(ASSET, 100, price=10.05, timeout=1.0))
    await asyncio.sleep(0)
    await _publish(broker, 10.0)
    buy = await buy_task
    assert buy.trades[0].price == 10.01

    broker.settle_t1()
    sell_task = asyncio.create_task(broker.sell(ASSET, 100, price=9.95, timeout=1.0))
    await asyncio.sleep(0)
    await _publish(broker, 10.0)
    sell = await sell_task
    assert sell.trades[0].price == 9.99
