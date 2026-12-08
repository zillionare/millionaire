"""Next-open accounting uses the bucket open, not its closing bar label."""

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.data.sqlite import db
from quantide.service.runner import BacktestRunner
from quantide.service.strategy_market import offline_market
from tests.unit.quantide.service import test_ac6001_final_acceptance as fixture


@pytest.mark.asyncio
async def test_real_backtest_records_lunch_and_overnight_orders_at_open(tmp_path: Path) -> None:
    class TwoSignals(BaseStrategy):
        BAR_INTERVAL = "30m"

        async def on_bar(self, tm):
            if tm.replace(tzinfo=None) in (fixture.SLOT_1130, fixture.SLOT_1500):
                await self.broker.buy_amount(fixture.ASSET_A, 10000, order_time=tm)

    scratch = tmp_path / "market"
    scratch.mkdir()
    daily, minutes, calendar, stocks = fixture._frozen_market(scratch)
    portfolio = "two-fixed-signals"
    path = tmp_path / "test.db"
    old = db.db_path
    with offline_market(daily, minutes, calendar, stocks, scratch):
        db.init(path)
        try:
            await BacktestRunner().run(
                TwoSignals,
                {"fill_mode": "next_open", "slippage": 0.0},
                start_date=fixture.DAY,
                end_date=fixture.DAY2,
                frame_type=FrameType.MIN30,
                initial_cash=1_000_000,
                portfolio_id=portfolio,
                db_path=str(path),
            )
            for rows in (db.orders_all(portfolio), db.trades_all(portfolio)):
                buys = rows.filter(pl.col("side") == 1).sort("tm")
                assert [tm.replace(tzinfo=None) for tm in buys["tm"]] == [
                    fixture.SLOT_1300,
                    fixture.NEXT_OPEN,
                ]
            # The fill price is the next bucket's fixed open, read through the
            # closing label (13:30 / 10:00), never that label's close.
            first_label = dt.datetime(2024, 1, 2, 13, 30)
            expected_opens = [
                float(
                    minutes.filter(
                        (pl.col("asset") == fixture.ASSET_A) & (pl.col("date") == label)
                    )["open"][0]
                )
                for label in (first_label, dt.datetime(2024, 1, 3, 10, 0))
            ]
            assert expected_opens[0] != float(
                minutes.filter(
                    (pl.col("asset") == fixture.ASSET_A) & (pl.col("date") == first_label)
                )["close"][0]
            )
            trades = db.trades_all(portfolio).filter(pl.col("side") == 1).sort("tm")
            assert [float(price) for price in trades["price"]] == pytest.approx(expected_opens)
        finally:
            db.close()
            if old:
                db.init(old)


@pytest.mark.asyncio
async def test_missing_target_open_bucket_does_not_fill_from_the_previous_bucket(
    tmp_path: Path,
) -> None:
    """A missing 13:30 bucket must not fill the 13:00 next-open from 11:30's open.

    The frozen market only removes ``000001.SZ``'s 13:30 bucket (whose open is
    the 13:00 fill).  The lunch next-open order has no valid target open, so it
    must not report a fill at 13:00 sourced from an earlier bucket.
    """

    class LunchSignal(BaseStrategy):
        BAR_INTERVAL = "30m"

        async def on_bar(self, tm):
            if tm.replace(tzinfo=None) == fixture.SLOT_1130:
                await self.broker.buy_amount(fixture.ASSET_A, 10000, order_time=tm)

    scratch = tmp_path / "market"
    scratch.mkdir()
    daily, minutes, calendar, stocks = fixture._frozen_market(scratch)
    missing_label = dt.datetime(2024, 1, 2, 13, 30)
    minutes = minutes.filter(
        ~((pl.col("asset") == fixture.ASSET_A) & (pl.col("date") == missing_label))
    )
    portfolio = "lunch-missing-open"
    path = tmp_path / "test.db"
    old = db.db_path
    with offline_market(daily, minutes, calendar, stocks, scratch):
        db.init(path)
        try:
            await BacktestRunner().run(
                LunchSignal,
                {"fill_mode": "next_open", "slippage": 0.0},
                start_date=fixture.DAY,
                end_date=fixture.DAY,
                frame_type=FrameType.MIN30,
                initial_cash=1_000_000,
                portfolio_id=portfolio,
                db_path=str(path),
            )
            trades = db.trades_all(portfolio)
            # No target open: the order must not be reported as filled at 13:00
            # from the 11:30 bucket's open.
            assert trades.is_empty() or trades.filter(pl.col("side") == 1).is_empty()
            orders = db.orders_all(portfolio)
            assert orders.is_empty() or all(
                tm.replace(tzinfo=None) != fixture.SLOT_1300 for tm in orders["tm"]
            )
        finally:
            db.close()
            if old:
                db.init(old)


@pytest.mark.asyncio
async def test_real_daily_next_open_marks_the_fill_at_the_open(tmp_path: Path) -> None:
    """The real daily runner fills and values a queued order at the open.

    Unlike the 30m path this must work through the daily proxy/kwarg path, not a
    broker call that passes ``fill_timing`` itself.  The pinned daily bar has a
    large open/close divergence so a close-based mark would be visible in both
    the fill price and the post-fill position value / total assets.
    """
    observed: dict[str, float] = {}

    class DailySignal(BaseStrategy):
        BAR_INTERVAL = "1d"

        async def on_bar(self, tm):
            if tm.replace(tzinfo=None).date() == fixture.DAY:
                await self.buy(fixture.ASSET_A, 100)
            elif tm.replace(tzinfo=None).date() == fixture.DAY2:
                # The next-open fill already happened at 09:30; nothing has
                # re-valued it to the session close yet, so this is the fill's
                # own (open) mark.
                pos = self.broker.positions[fixture.ASSET_A]
                observed["mv"] = float(pos.mv)
                observed["total"] = float(self.broker.total_asset())
                observed["cash"] = float(self.broker.cash)

    scratch = tmp_path / "market"
    scratch.mkdir()
    daily, minutes, calendar_path, stocks = fixture._frozen_market(scratch)
    target, day2 = fixture.ASSET_A, fixture.DAY2

    def pin(column: str, value: float) -> pl.Expr:
        return (
            pl.when((pl.col("asset") == target) & (pl.col("date") == day2))
            .then(pl.lit(value))
            .otherwise(pl.col(column))
            .alias(column)
        )

    daily = daily.with_columns(pin("open", 10.0)).with_columns(pin("close", 10.4))
    portfolio = "daily-next-open-open-mark"
    path = tmp_path / "daily.db"
    old = db.db_path
    with offline_market(daily, minutes, calendar_path, stocks, scratch):
        db.init(path)
        try:
            await BacktestRunner().run(
                DailySignal,
                {
                    "fill_mode": "next_open",
                    "slippage": 0.0,
                    "commission": 0.0,
                    "min_commission": 0.0,
                    "transfer_fee": 0.0,
                    "stamp_duty": 0.0,
                },
                start_date=fixture.DAY,
                end_date=fixture.DAY2,
                frame_type=FrameType.DAY,
                initial_cash=100_000,
                portfolio_id=portfolio,
                db_path=str(path),
            )
            trades = db.trades_all(portfolio)
            buys = trades.filter(pl.col("side") == 1).sort("tm")
            assert buys.height >= 1
            assert float(buys["price"][0]) == pytest.approx(10.0)
            # Position marked at the 10.0 open, not the 10.4 close.
            assert observed["mv"] == pytest.approx(100 * 10.0)
            assert observed["cash"] == pytest.approx(100_000 - 100 * 10.0)
            assert observed["total"] == pytest.approx(100_000)
        finally:
            db.close()
            if old:
                db.init(old)
