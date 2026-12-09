"""End-to-end: the real runner settles daily equity at each session's raw close.

Drives ``BacktestRunner`` over the frozen offline daily sample.  Strategies only
submit orders; fills, matching, snapshots and the new end-of-session settlement
are production code.  Expected totals are recomputed here from the trade ledger
and the sample's raw closes, so a fill-time mark (the open) cannot satisfy them.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.core.enums import FrameType
from quantide.core.strategy import BaseStrategy
from quantide.data.sqlite import db
from quantide.service.runner import BacktestRunner
from quantide.service.strategy_market import offline_market, prepare_request_market, sample_root

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
START = dt.date(2024, 1, 2)
END = dt.date(2024, 1, 8)


def _daily_market(scratch: Path) -> tuple[pl.DataFrame, Path, Path]:
    daily, _minutes, calendar_path, stock_path = prepare_request_market(
        sample_root(), scratch, START, END, "1d"
    )
    return daily, calendar_path, stock_path


def _raw_closes(daily: pl.DataFrame) -> dict[tuple[dt.date, str], float]:
    return {
        (row["date"], row["asset"]): float(row["close"])
        for row in daily.select(["date", "asset", "close"]).iter_rows(named=True)
    }


def _expected_equity(
    trades: pl.DataFrame, closes: dict[tuple[dt.date, str], float], principal: float
) -> dict[dt.date, tuple[float, float]]:
    """Cash and close-marked market value after each session's fills."""
    cash = principal
    holdings: dict[str, float] = {}
    by_day: dict[dt.date, list[dict]] = {}
    for trade in trades.sort("tm").iter_rows(named=True):
        by_day.setdefault(trade["tm"].date(), []).append(trade)
    result: dict[dt.date, tuple[float, float]] = {}
    for day in sorted(by_day):
        for trade in by_day[day]:
            amount, fee = float(trade["amount"]), float(trade["fee"])
            shares = float(trade["shares"])
            if int(trade["side"]) == 1:
                cash -= amount + fee
                holdings[trade["asset"]] = holdings.get(trade["asset"], 0.0) + shares
            else:
                cash += amount - fee
                holdings[trade["asset"]] = holdings.get(trade["asset"], 0.0) - shares
                if holdings[trade["asset"]] <= 1e-9:
                    del holdings[trade["asset"]]
        market_value = sum(qty * closes[(day, asset)] for asset, qty in holdings.items())
        result[day] = (cash, market_value)
    return result


async def _run(
    strategy_cls: type[BaseStrategy],
    portfolio: str,
    path: Path,
    *,
    end: dt.date = END,
    **config,
) -> None:
    await BacktestRunner().run(
        strategy_cls,
        {
            "fill_mode": "next_open",
            "slippage": 0.0,
            "commission": 0.0,
            "min_commission": 0.0,
            "transfer_fee": 0.0,
            "stamp_duty": 0.0,
            **config,
        },
        start_date=START,
        end_date=end,
        frame_type=FrameType.DAY,
        initial_cash=100_000,
        portfolio_id=portfolio,
        db_path=str(path),
    )


@pytest.mark.asyncio
async def test_daily_next_open_buys_are_marked_at_each_sessions_close(tmp_path: Path) -> None:
    """A buy on one session and an untouched holding on the next both mark at close."""

    class BuyOneThenAnother(BaseStrategy):
        BAR_INTERVAL = "1d"

        async def on_bar(self, tm):
            day = tm.replace(tzinfo=None).date()
            if day == START:
                await self.broker.buy(ASSET_A, 100)
            elif day == dt.date(2024, 1, 3):
                await self.broker.buy(ASSET_B, 100)

    scratch = tmp_path / "market"
    scratch.mkdir()
    daily, calendar_path, stock_path = _daily_market(scratch)
    portfolio = "eod-runner-daily"
    path = tmp_path / "daily.db"
    old = db.db_path
    with offline_market(daily, None, calendar_path, stock_path, scratch):
        db.init(path)
        try:
            await _run(BuyOneThenAnother, portfolio, path)
            trades = db.trades_all(portfolio)
            assert trades.filter(pl.col("side") == 1).height == 2
            closes = _raw_closes(daily)
            expected = _expected_equity(trades, closes, 100_000)
            assets = {row["dt"]: row for row in db.assets_all(portfolio).iter_rows(named=True)}
            for day, (cash, market_value) in expected.items():
                record = assets[day]
                assert record["cash"] == pytest.approx(cash), day
                assert record["market_value"] == pytest.approx(market_value), day
                assert record["total"] == pytest.approx(cash + market_value), day
        finally:
            db.close()
            if old:
                db.init(old)


@pytest.mark.asyncio
async def test_final_session_buy_is_marked_at_its_close_not_the_open(tmp_path: Path) -> None:
    """The run's last session has no following clock; it must still mark at close."""

    class BuyOnFinalDay(BaseStrategy):
        BAR_INTERVAL = "1d"

        async def on_bar(self, tm):
            if tm.replace(tzinfo=None).date() == dt.date(2024, 1, 8):
                await self.broker.buy(ASSET_A, 100)

    scratch = tmp_path / "market"
    scratch.mkdir()
    daily, calendar_path, stock_path = _daily_market(scratch)
    last_day = daily["date"].max()
    portfolio = "eod-runner-final"
    path = tmp_path / "final.db"
    old = db.db_path
    with offline_market(daily, None, calendar_path, stock_path, scratch):
        db.init(path)
        try:
            await _run(
                BuyOnFinalDay,
                portfolio,
                path,
                end=last_day,
            )
            trades = db.trades_all(portfolio)
            assert trades.filter(pl.col("side") == 1).height == 1
            buy = trades.filter(pl.col("side") == 1).row(0, named=True)
            # T+1 keeps the same-day position unsellable, so it survives to EOD.
            close = _raw_closes(daily)[(buy["tm"].date(), ASSET_A)]
            assert close != pytest.approx(float(buy["price"]))
            record = db.get_asset(portfolio_id=portfolio, dt=buy["tm"].date())
            assert record is not None
            assert record.market_value == pytest.approx(100 * close)
            assert record.total == pytest.approx(record.cash + 100 * close)
        finally:
            db.close()
            if old:
                db.init(old)
