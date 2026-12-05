import datetime

import polars as pl
import pytest

from quantide.core.enums import FrameType, OrderSide
from quantide.core.strategy import BaseStrategy
from quantide.data.sqlite import db
from quantide.service import runner as runner_module
from quantide.service.runner import BacktestRunner
from quantide.strategies.example.dual_ma import DualMAStrategy


class StaticDailyFeed:
    def __init__(self, rows: list[dict]):
        self._bars = pl.DataFrame(rows).sort("date")

    def _filter(self, start=None, end=None, assets=None) -> pl.DataFrame:
        df = self._bars
        if assets:
            df = df.filter(pl.col("asset").is_in(assets))
        if start is not None:
            start_date = start.date() if isinstance(start, datetime.datetime) else start
            df = df.filter(pl.col("date") >= start_date)
        if end is not None:
            end_date = end.date() if isinstance(end, datetime.datetime) else end
            df = df.filter(pl.col("date") <= end_date)
        return df.sort("date")

    def get_bars_in_range(
        self,
        start: datetime.date | datetime.datetime,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: bool = True,
    ) -> pl.DataFrame:
        _ = adjust
        _ = eager_mode
        return self._filter(start=start, end=end, assets=assets)

    def get_bars(
        self,
        n: int,
        end: datetime.date | datetime.datetime | None = None,
        assets: list[str] | None = None,
        adjust: str | None = "qfq",
        eager_mode: bool = True,
    ) -> pl.DataFrame:
        _ = adjust
        _ = eager_mode
        return self._filter(end=end, assets=assets).tail(n)

    def get_price_for_match(self, asset: str, tm: datetime.datetime) -> pl.DataFrame:
        return self._filter(start=tm.date(), end=tm.date(), assets=[asset])

    def get_trade_price_limits(self, asset: str, dt: datetime.date) -> tuple[float, float]:
        df = self._filter(start=dt, end=dt, assets=[asset])
        if df.is_empty():
            return 0.0, 0.0
        row = df.row(0, named=True)
        return float(row["down_limit"]), float(row["up_limit"])

    def get_close_adjust_factor(
        self,
        assets: list[str],
        start: datetime.date,
        end: datetime.date,
    ) -> pl.DataFrame:
        return self._filter(start=start, end=end, assets=assets).select(
            pl.col("date"),
            pl.col("asset"),
            pl.col("close"),
            pl.col("adjust"),
        )


class QuoteThresholdStrategy(BaseStrategy):
    async def init(self):
        pass

    async def on_bar(self, tm) -> None:
        # SC-04: ``on_bar`` only receives the bar timestamp. Frame is observed
        # via ``self.interval`` and the latest quote is read from the broker.
        if self.interval != FrameType.DAY.value:
            return

        try:
            hist = self.broker.get_history("000001.SZ", 1, tm, "1d")
            price = float(hist["close"].to_list()[-1])
        except Exception:
            return
        if price > 11 and "000001.SZ" not in self.broker.positions:
            await self.broker.buy_amount("000001.SZ", 100000, price=0, order_time=tm)


@pytest.mark.asyncio
async def test_dual_ma_strategy_executes_buy_and_sell_in_backtest(calendar, monkeypatch):
    db.init(":memory:")
    feed = StaticDailyFeed(
        [
            {
                "date": datetime.date(2024, 1, 2),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 3),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 4),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 5),
                "asset": "000001.SZ",
                "open": 12.0,
                "close": 12.0,
                "up_limit": 13.0,
                "down_limit": 11.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 8),
                "asset": "000001.SZ",
                "open": 8.0,
                "close": 8.0,
                "up_limit": 9.0,
                "down_limit": 7.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 9),
                "asset": "000001.SZ",
                "open": 7.0,
                "close": 7.0,
                "up_limit": 8.0,
                "down_limit": 6.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
        ]
    )
    monkeypatch.setattr(runner_module, "daily_bars", feed)

    runner = BacktestRunner()
    result = await runner.run(
        DualMAStrategy,
        {
            "symbol": "000001.SZ",
            "fast": 1,
            "slow": 2,
            "invest": 100000,
            "universe": ["000001.SZ"],
            "slippage": 0.0,
        },
        start_date=datetime.date(2024, 1, 5),
        end_date=datetime.date(2024, 1, 9),
        frame_type=FrameType.DAY,
        initial_cash=200000,
        portfolio_id="dual-ma-example",
    )

    assert result["portfolio_id"] == "dual-ma-example"

    trades = db.trades_all(portfolio_id="dual-ma-example")
    assert trades is not None
    assert trades.height == 2
    assert trades["asset"].to_list() == ["000001.SZ", "000001.SZ"]
    assert trades["side"].to_list() == [OrderSide.BUY.value, OrderSide.SELL.value]
    assert trades["tm"].to_list() == [
        datetime.datetime(2024, 1, 8, 9, 30),
        datetime.datetime(2024, 1, 9, 9, 30),
    ]
    assert trades["price"].to_list() == [8.0, 7.0]

    orders = db.orders_all(portfolio_id="dual-ma-example")
    assert orders.height == 2


@pytest.mark.asyncio
async def test_daily_quote_uses_previous_close_for_open_signal(calendar, monkeypatch):
    db.init(":memory:")
    feed = StaticDailyFeed(
        [
            {
                "date": datetime.date(2024, 1, 4),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 5),
                "asset": "000001.SZ",
                "open": 12.0,
                "close": 12.0,
                "up_limit": 13.0,
                "down_limit": 11.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 8),
                "asset": "000001.SZ",
                "open": 8.0,
                "close": 8.0,
                "up_limit": 9.0,
                "down_limit": 7.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 9),
                "asset": "000001.SZ",
                "open": 7.0,
                "close": 7.0,
                "up_limit": 8.0,
                "down_limit": 6.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
        ]
    )
    monkeypatch.setattr(runner_module, "daily_bars", feed)

    runner = BacktestRunner()
    await runner.run(
        QuoteThresholdStrategy,
        {"universe": ["000001.SZ"], "slippage": 0.0},
        start_date=datetime.date(2024, 1, 5),
        end_date=datetime.date(2024, 1, 9),
        frame_type=FrameType.DAY,
        initial_cash=200000,
        portfolio_id="daily-quote-open-signal",
    )

    trades = db.trades_all(portfolio_id="daily-quote-open-signal")
    assert trades is not None
    assert trades.height == 2
    assert trades["side"].to_list() == [OrderSide.BUY.value, OrderSide.SELL.value]
    assert trades["tm"].to_list()[0] == datetime.datetime(2024, 1, 8, 9, 30)
    assert trades["price"].to_list()[0] == 8.0


@pytest.mark.asyncio
async def test_dual_ma_default_slippage_001_and_fill_modes_match_exact_prices(
    calendar, monkeypatch
):
    """Independent exact proof of the 0.001 default slippage across next_open vs cheat_on_close."""
    db.init(":memory:")
    feed = StaticDailyFeed(
        [
            {
                "date": datetime.date(2024, 1, 2),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 3),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 4),
                "asset": "000001.SZ",
                "open": 10.0,
                "close": 10.0,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 5),
                "asset": "000001.SZ",
                "open": 12.0,
                "close": 12.0,
                "up_limit": 13.5,
                "down_limit": 10.5,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 8),
                "asset": "000001.SZ",
                "open": 8.0,
                "close": 8.0,
                "up_limit": 9.0,
                "down_limit": 7.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
            {
                "date": datetime.date(2024, 1, 9),
                "asset": "000001.SZ",
                "open": 7.0,
                "close": 7.0,
                "up_limit": 8.0,
                "down_limit": 6.0,
                "volume": 10000.0,
                "adjust": 1.0,
            },
        ]
    )
    monkeypatch.setattr(runner_module, "daily_bars", feed)

    base_cfg = {
        "symbol": "000001.SZ",
        "fast": 1,
        "slow": 2,
        "invest": 100000,
        "universe": ["000001.SZ"],
    }

    # 1. Default next_open with default 0.001 slippage (omitted in config):
    #    buy signal on 01-05 fills on 01-08 open (8.0 * 1.001 = 8.008 → tick
    #    rounds a buy up to 8.01), sell signal on 01-08 fills on 01-09 open
    #    (7.0 * 0.999 = 6.993 → a sell rounds down to 6.99).  AC-6013.
    await BacktestRunner().run(
        DualMAStrategy,
        {**base_cfg, "fill_mode": "next_open"},
        start_date=datetime.date(2024, 1, 5),
        end_date=datetime.date(2024, 1, 9),
        frame_type=FrameType.DAY,
        initial_cash=200000,
        portfolio_id="dual-ma-default-next-open",
    )
    next_open_trades = db.trades_all(portfolio_id="dual-ma-default-next-open").sort("tm")
    assert next_open_trades["tm"].to_list() == [
        datetime.datetime(2024, 1, 8, 9, 30),
        datetime.datetime(2024, 1, 9, 9, 30),
    ]
    assert next_open_trades["price"].to_list() == [8.01, 6.99]

    # 2. cheat_on_close with default 0.001 slippage fills on the signal day close:
    #    01-05 close (12.0 * 1.001 = 12.012 → 12.02), 01-08 close
    #    (8.0 * 0.999 = 7.992 → 7.99).  AC-6013.
    await BacktestRunner().run(
        DualMAStrategy,
        {**base_cfg, "fill_mode": "cheat_on_close"},
        start_date=datetime.date(2024, 1, 5),
        end_date=datetime.date(2024, 1, 9),
        frame_type=FrameType.DAY,
        initial_cash=200000,
        portfolio_id="dual-ma-default-close",
    )
    close_trades = db.trades_all(portfolio_id="dual-ma-default-close").sort("tm")
    assert close_trades["tm"].dt.date().to_list() == [
        datetime.date(2024, 1, 5),
        datetime.date(2024, 1, 8),
    ]
    assert close_trades["price"].to_list() == [12.02, 7.99]
