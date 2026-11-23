"""Unified ``fill_mode`` / ``slippage`` execution contract.

The user-facing form only exposes two execution knobs.  Slippage must apply in
both fill modes (next-open and close), and legacy keys must still resolve so old
saved configs keep working.
"""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace

import polars as pl
import pytest

from quantide.config.settings import DEFAULT_TIMEZONE
from quantide.data.models import Position
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.backtest_options import resolve_fill_mode, resolve_slippage

cfg = SimpleNamespace(TIMEZONE=DEFAULT_TIMEZONE)


def _dt(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    value = datetime.datetime.combine(day, datetime.time(hour, minute))
    if hasattr(cfg.TIMEZONE, "localize"):
        return cfg.TIMEZONE.localize(value)
    return value.replace(tzinfo=cfg.TIMEZONE)


class _Feed:
    def __init__(self) -> None:
        self.match_data = pl.DataFrame([])

    def get_price_for_match(self, asset, tm):
        return None if self.match_data.is_empty() else self.match_data

    def get_trade_price_limits(self, asset, dt):
        if self.match_data.is_empty():
            return 0.0, 0.0
        row = self.match_data.row(0, named=True)
        return row.get("down_limit", 0.0), row.get("up_limit", 0.0)

    def get_close_factor(self, assets, start, end):
        return pl.DataFrame(
            [], schema={"dt": pl.Date, "asset": pl.Utf8, "close": pl.Float64, "factor": pl.Float64}
        )

    def get_close_adjust_factor(self, assets, start, end):
        return self.get_close_factor(assets, start, end)


def _broker(
    calendar, portfolio_id: str, *, slippage: float
) -> tuple[BacktestBroker, _Feed]:
    db.init(":memory:")
    feed = _Feed()
    broker = BacktestBroker(
        bt_start=datetime.date(2024, 1, 2),
        bt_end=datetime.date(2024, 1, 10),
        portfolio_id=portfolio_id,
        data_feed=feed,
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        slippage=slippage,
    )
    return broker, feed


def _daily_bars(day: datetime.date) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [day],
            "open": [10.0],
            "close": [10.5],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )


def test_slippage_applies_to_next_open_buy_and_sell(calendar) -> None:
    broker, feed = _broker(calendar, "slip-open", slippage=0.002)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day)

    buy = asyncio.run(broker.buy("000001.SZ", 100, 0, _dt(day, 9, 30)))
    assert buy.trades[0].price == pytest.approx(10.0 * 1.002)

    broker._positions["000001.SZ"] = Position(
        portfolio_id="slip-open",
        dt=datetime.date(2024, 1, 1),
        asset="000001.SZ",
        shares=100,
        price=10.0,
        avail=100,
        mv=1000.0,
        profit=0.0,
    )
    sell = asyncio.run(broker.sell("000001.SZ", 100, 0, _dt(day, 9, 30)))
    assert sell.trades[0].price == pytest.approx(10.0 * 0.998)


def test_slippage_applies_to_close_fill_buy_and_sell(calendar) -> None:
    broker, feed = _broker(calendar, "slip-close", slippage=0.002)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day)

    buy = asyncio.run(broker.buy("000001.SZ", 100, 0, _dt(day, 14, 57)))
    assert buy.trades[0].price == pytest.approx(10.5 * 1.002)

    broker._positions["000001.SZ"] = Position(
        portfolio_id="slip-close",
        dt=datetime.date(2024, 1, 1),
        asset="000001.SZ",
        shares=100,
        price=10.0,
        avail=100,
        mv=1000.0,
        profit=0.0,
    )
    sell = asyncio.run(broker.sell("000001.SZ", 100, 0, _dt(day, 14, 57)))
    assert sell.trades[0].price == pytest.approx(10.5 * 0.998)


def test_zero_slippage_keeps_raw_fill_price(calendar) -> None:
    broker, feed = _broker(calendar, "slip-zero", slippage=0.0)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day)

    trade = asyncio.run(broker.buy("000001.SZ", 100, 0, _dt(day, 9, 30))).trades[0]

    assert trade.price == pytest.approx(10.0)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"fill_mode": "next_open"}, "next_open"),
        ({"fill_mode": "cheat_on_close"}, "cheat_on_close"),
        ({}, "next_open"),
        # Legacy keys remain readable for old saved configs.
        ({"fill_timing": "next_open"}, "next_open"),
        ({"fill_timing": "auction_close"}, "cheat_on_close"),
        ({"cheat_on_close": True}, "cheat_on_close"),
        ({"fill_mode": "nonsense"}, "next_open"),
    ],
)
def test_resolve_fill_mode_accepts_legacy_keys(config, expected) -> None:
    assert resolve_fill_mode(config) == expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"slippage": 0.004}, 0.004),
        ({}, 0.001),
        ({"slippage_pct": 0.003}, 0.003),
        ({"auction_epsilon": 0.002}, 0.002),
        ({"slippage": -1}, 0.0),
        ({"slippage": "bad", "slippage_pct": 0.005}, 0.005),
    ],
)
def test_resolve_slippage_accepts_legacy_keys(config, expected) -> None:
    assert resolve_slippage(config) == pytest.approx(expected)


def test_fixed_limit_buy_never_fills_above_its_own_limit(calendar) -> None:
    """A limit order must not fill through its limit because of slippage."""
    broker, feed = _broker(calendar, "limit-clamp-buy", slippage=0.002)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day)

    trade = asyncio.run(broker.buy("000001.SZ", 100, 10.0, _dt(day, 9, 30))).trades[0]

    assert trade.price == pytest.approx(10.0)


def test_fixed_limit_sell_never_fills_below_its_own_limit(calendar) -> None:
    broker, feed = _broker(calendar, "limit-clamp-sell", slippage=0.002)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day)
    broker._positions["000001.SZ"] = Position(
        portfolio_id="limit-clamp-sell",
        dt=datetime.date(2024, 1, 1),
        asset="000001.SZ",
        shares=100,
        price=10.0,
        avail=100,
        mv=1000.0,
        profit=0.0,
    )

    # A sell limit at the base price: slippage alone would fill below it.
    trade = asyncio.run(broker.sell("000001.SZ", 100, 10.0, _dt(day, 9, 30))).trades[0]

    assert trade.price == pytest.approx(10.0)


def test_auction_limit_covers_slippage_larger_than_epsilon(calendar) -> None:
    """The auction protective limit is at least ``max(epsilon, slippage)``."""
    broker, feed = _broker(calendar, "auction-limit", slippage=0.003)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day)

    trade = asyncio.run(broker.buy("000001.SZ", 100, 0, _dt(day, 14, 57))).trades[0]

    limit = 10.5 * (1.0 + 0.003)
    assert trade.price == pytest.approx(limit)
    assert trade.price <= limit + 1e-9


def test_minute_fill_rejects_a_slipped_price_at_the_daily_limit(calendar) -> None:
    """The minute path must apply the limit check *after* slippage."""
    from quantide.core.errors import LimitPrice

    broker, feed = _broker(calendar, "minute-limit", slippage=0.002)
    broker._match_level = "minute"
    day = datetime.date(2024, 1, 2)
    feed.match_data = pl.DataFrame(
        {
            "date": [day],
            "open": [10.98],
            "close": [10.98],
            "high": [10.99],
            "low": [10.9],
            "price": [10.98],
            "tm": [_dt(day, 9, 30)],
            "volume": [1000.0],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )

    with pytest.raises(LimitPrice):
        asyncio.run(broker.buy("000001.SZ", 100, 0, _dt(day, 9, 30)))


def test_funds_check_reserves_the_highest_possible_fill_price(calendar) -> None:
    """Cash must be reserved at ``max(bid, slipped)``, never at the lower bid."""
    broker, feed = _broker(calendar, "cash-guard", slippage=0.002)
    day = datetime.date(2024, 1, 2)
    feed.match_data = _daily_bars(day).with_columns(pl.lit(10.05).alias("up_limit"))
    broker._cash = 1_006.0

    asyncio.run(broker.buy("000001.SZ", 100, 0, _dt(day, 9, 30)))

    # 10.05 * 100 was reserved; the actual fill was 10.02 * 100.
    assert broker._cash == pytest.approx(1_006.0 - 1_002.0)
    assert broker._cash >= 0
