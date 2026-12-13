"""Next-open market-limit refusals are order outcomes, not failed replays."""

import datetime as dt

import polars as pl
import pytest

from quantide.core.enums import OrderStatus
from quantide.core.errors import LimitPrice, NoDataForMatch
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.runner import _BacktestNextOpenBrokerProxy
from tests.unit.quantide.service.test_backtest_broker import MockDataFeed, make_dt

ASSET = "603004.SH"
OTHER = "000001.SZ"
DAY = dt.date(2024, 1, 2)
NEXT = dt.date(2024, 1, 3)


def _bar(day, price, lower=22.16, upper=27.08):
    return pl.DataFrame(
        {
            "date": [day],
            "open": [price],
            "close": [24.0],
            "down_limit": [lower],
            "up_limit": [upper],
        }
    )


@pytest.fixture
def queued_broker(tmp_path, calendar):
    db.init(tmp_path / "queue.db")
    feed = MockDataFeed()
    feed.match_data = _bar(DAY, 24.0)
    broker = BacktestBroker(
        DAY,
        NEXT,
        "limit-test",
        feed,
        principal=100_000,
        slippage=0,
        commission=0,
        transfer_fee=0,
        stamp_duty=0,
        min_commission=0,
    )
    return broker, feed, _BacktestNextOpenBrokerProxy(broker, fill_at_open=True)


@pytest.mark.asyncio
async def test_next_open_limit_down_preserves_position_and_processes_next_order(queued_broker):
    broker, feed, proxy = queued_broker
    await broker.buy(ASSET, 100, price=0, order_time=make_dt(DAY, 9, 30))
    cash = broker.cash
    feed.match_data = _bar(NEXT, 22.16)
    await proxy.sell(ASSET, 100, price=0)
    await proxy.buy(OTHER, 100, price=0)
    await proxy.flush(make_dt(NEXT, 9, 30))
    assert proxy.pending == []
    assert broker.positions[ASSET].shares == 100 and broker.positions[ASSET].avail == 100
    assert broker.positions[OTHER].shares == 100
    assert broker.cash == pytest.approx(cash - 2216)
    orders = db.orders_all("limit-test")
    rejected = orders.filter(pl.col("status") == OrderStatus.JUNK.value)
    assert rejected["asset"].to_list() == [ASSET]
    assert rejected["filled"].to_list() == [0]
    assert db.trades_all("limit-test").height == 2


@pytest.mark.asyncio
async def test_next_open_limit_up_buy_is_not_filled(queued_broker):
    broker, feed, proxy = queued_broker
    feed.match_data = _bar(NEXT, 27.08)
    await proxy.buy_amount(ASSET, 10_000, price=0)
    await proxy.flush(make_dt(NEXT, 9, 30))
    assert broker.cash == 100_000 and ASSET not in broker.positions
    assert db.orders_all("limit-test")["status"].to_list() == [OrderStatus.JUNK.value]


@pytest.mark.asyncio
async def test_next_open_missing_limits_or_daily_prices_are_still_errors(queued_broker):
    _, feed, proxy = queued_broker
    feed.match_data = _bar(NEXT, 24.0, upper=0.0)
    await proxy.buy(ASSET, 100, price=0)
    with pytest.raises(LimitPrice):
        await proxy.flush(make_dt(NEXT, 9, 30))
    feed.match_data = pl.DataFrame()
    await proxy.buy(OTHER, 100, price=0)
    with pytest.raises(NoDataForMatch):
        await proxy.flush(make_dt(NEXT, 9, 30))


@pytest.mark.asyncio
@pytest.mark.parametrize("suspended", [True, False])
async def test_unquoted_holding_does_not_fill_or_block_another_asset(queued_broker, suspended):
    broker, feed, proxy = queued_broker
    await broker.buy(ASSET, 100, price=0, order_time=make_dt(DAY, 9, 30))
    cash = broker.cash
    other = _bar(NEXT, 24.0).with_columns(pl.lit(OTHER).alias("asset"))
    missing = other.with_columns(pl.lit(0).alias("volume")) if suspended else pl.DataFrame()
    feed.get_bars_in_range = lambda *args, **kwargs: other
    feed.get_price_for_match = lambda asset, tm: missing if asset == ASSET else other
    await proxy.sell(ASSET, 100, price=0)
    await proxy.buy(OTHER, 100, price=0)
    await proxy.flush(make_dt(NEXT, 9, 30))
    assert broker.positions[ASSET].shares == 100
    assert broker.positions[OTHER].shares == 100
    assert broker.cash == pytest.approx(cash - 2400)
    assert db.trades_all("limit-test").height == 2
