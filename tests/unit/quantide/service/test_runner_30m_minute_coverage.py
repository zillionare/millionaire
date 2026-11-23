"""30m 回测：分钟行情预检与真实撮合回归。"""

from __future__ import annotations

import asyncio
import datetime
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import FrameType, OrderSide
from quantide.core.errors import NoDataForMatch
from quantide.core.strategy import BaseStrategy
from quantide.data.models.calendar import calendar
from quantide.data.models.minute_bars import MinuteBars
from quantide.data.sqlite import db
from quantide.data.stores.minute_bars import MinuteBarsStore
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.data_coverage import DataCoverageError
from quantide.service.datafeed import BarsFeedImpl
from quantide.service.runner import BacktestRunner


class _Strategy30m(BaseStrategy):
    BAR_INTERVAL = "30m"


@pytest.fixture
def loaded_calendar(asset_dir):
    calendar.load(asset_dir / "baseline_calendar.parquet")
    return calendar


def _minute_frame(day: datetime.date) -> pl.DataFrame:
    closes = [10.5, 10.6, 10.7, 10.8, 10.9, 11.0, 11.1, 11.2]
    times = ["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00"]
    dates = [
        datetime.datetime.combine(day, datetime.time.fromisoformat(value)) for value in times
    ]
    return pl.DataFrame(
        {
            "date": dates,
            "asset": ["000001.SZ"] * len(dates),
            "open": closes,
            "high": [value + 0.1 for value in closes],
            "low": [value - 0.1 for value in closes],
            "close": closes,
            "volume": [100.0] * len(dates),
            "amount": [100000.0] * len(dates),
        }
    ).with_columns(pl.col("date").cast(pl.Datetime("ms")))


class _EmptyMinuteStore:
    def available_sessions(self, assets: list[str], start: datetime.date, end: datetime.date):
        return {}


def test_prepare_run_inputs_blocks_30m_without_minute_data(
    monkeypatch, loaded_calendar, tmp_path
) -> None:
    from quantide.service import data_coverage

    store = MinuteBarsStore(tmp_path / "minute30", loaded_calendar)
    monkeypatch.setattr("quantide.data.get_minute_bars_store", lambda: store)
    monkeypatch.setattr(
        data_coverage, "validate_backtest_coverage", lambda *args, **kwargs: None
    )

    with pytest.raises(DataCoverageError) as excinfo:
        BacktestRunner()._prepare_run_inputs(
            _Strategy30m,
            {"symbols": ["000001.SZ"]},
            datetime.date(2024, 1, 2),
            datetime.date(2024, 1, 3),
            FrameType.MIN30,
            None,
        )

    message = str(excinfo.value)
    assert "30 分钟回测缺少已收盘分钟行情" in message
    assert "000001.SZ" in message
    assert "2024-01-02~2024-01-03" in message


def test_prepare_run_inputs_allows_30m_with_closed_minute_bars(
    monkeypatch, loaded_calendar, tmp_path
) -> None:
    from quantide.service import data_coverage

    store = MinuteBarsStore(tmp_path / "minute30", loaded_calendar)
    day = datetime.date(2024, 1, 2)
    store.append_data(_minute_frame(day))
    monkeypatch.setattr("quantide.data.get_minute_bars_store", lambda: store)
    monkeypatch.setattr(
        data_coverage, "validate_backtest_coverage", lambda *args, **kwargs: None
    )

    _, start, end, benchmark = BacktestRunner()._prepare_run_inputs(
        _Strategy30m,
        {"symbols": ["000001.SZ"]},
        day,
        day,
        FrameType.MIN30,
        None,
    )

    assert start == end == day
    assert benchmark == ""


def test_prepare_run_inputs_does_not_require_minute_data_for_daily_runs(
    monkeypatch, loaded_calendar
) -> None:
    from quantide.service import data_coverage

    called: list[object] = []
    monkeypatch.setattr(
        data_coverage, "validate_backtest_coverage", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        data_coverage,
        "validate_minute_backtest_coverage",
        lambda *args, **kwargs: called.append(args),
    )

    BacktestRunner()._prepare_run_inputs(
        BaseStrategy,
        {},
        datetime.date(2024, 1, 2),
        datetime.date(2024, 1, 3),
        FrameType.DAY,
        None,
    )

    assert called == []


class _DailyAux:
    def get_bars_in_range(
        self,
        start: datetime.date,
        end: datetime.date | None = None,
        assets: list[str] | None = None,
        adjust: str | None = None,
        eager_mode: bool = True,
    ) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "date": [datetime.date(2024, 1, 2)],
                "asset": ["000001.SZ"],
                "adjust": [1.0],
                "is_st": [False],
                "up_limit": [11.5],
                "down_limit": [9.5],
            }
        )


class _TwoDayDailyAux(_DailyAux):
    """Daily reference rows for both T+1 test days."""

    def get_bars_in_range(self, start, end=None, assets=None, adjust=None, eager_mode=True):
        return pl.DataFrame(
            {
                "date": [datetime.date(2024, 1, 2), datetime.date(2024, 1, 3)],
                "asset": ["000001.SZ", "000001.SZ"],
                "adjust": [1.0, 1.0],
                "is_st": [False, False],
                "up_limit": [11.5, 11.8],
                "down_limit": [9.5, 9.8],
            }
        )


class _MinuteAuxFeed(BarsFeedImpl):
    """Minute matching feed: the broker only needs these four capabilities."""

    def __init__(self) -> None:
        super().__init__()
        self.limits = (9.5, 11.5)

    def get_price_for_match(self, asset: str, tm: datetime.datetime) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "date": [datetime.date(2024, 1, 2)],
                "open": [10.0],
                "close": [10.0],
                "up_limit": [11.5],
                "down_limit": [9.5],
            }
        )

    def get_trade_price_limits(self, asset: str, dt: datetime.date) -> tuple[float, float]:
        return self.limits

    def get_close_adjust_factor(
        self, assets: list[str], start: datetime.date, end: datetime.date
    ) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "dt": [datetime.date(2024, 1, 2)],
                "asset": ["000001.SZ"],
                "close": [10.0],
                "factor": [1.0],
            }
        )


def _minute_model(tmp_path, loaded_calendar, monkeypatch) -> MinuteBars:
    store = MinuteBarsStore(tmp_path / "minute30", loaded_calendar)
    store.append_data(_minute_frame(datetime.date(2024, 1, 2)))
    model = MinuteBars().connect(store)
    from quantide.data.models import minute_bars as minute_module

    monkeypatch.setattr(minute_module, "daily_bars", _DailyAux())
    return model


def test_30m_broker_matches_buy_from_closed_minute_bar(tmp_path, loaded_calendar, monkeypatch):
    db.init(":memory:")
    model = _minute_model(tmp_path, loaded_calendar, monkeypatch)
    feed = _MinuteAuxFeed()
    broker = BacktestBroker(
        bt_start=datetime.date(2024, 1, 2),
        bt_end=datetime.date(2024, 1, 3),
        portfolio_id="bt-30m-match",
        data_feed=feed,
        minute_bars=model,
        match_level="minute",
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
    )

    result = asyncio.run(
        broker.buy(
            "000001.SZ", 100, 0, loaded_calendar.replace_time(datetime.date(2024, 1, 2), 10, 0)
        )
    )

    assert len(result.trades) == 1
    assert result.trades[0].price == pytest.approx(10.5)
    assert result.trades[0].tm == datetime.datetime(2024, 1, 2, 10, 0)


def test_30m_broker_does_not_fall_back_to_daily_when_minute_bar_missing(
    tmp_path, loaded_calendar, monkeypatch
):
    db.init(":memory:")
    model = _minute_model(tmp_path, loaded_calendar, monkeypatch)
    feed = _MinuteAuxFeed()
    broker = BacktestBroker(
        bt_start=datetime.date(2024, 1, 2),
        bt_end=datetime.date(2024, 1, 3),
        portfolio_id="bt-30m-no-fallback",
        data_feed=feed,
        minute_bars=model,
        match_level="minute",
        principal=1_000_000,
    )

    with pytest.raises(NoDataForMatch):
        asyncio.run(
            broker.buy(
                "000001.SZ",
                100,
                0,
                loaded_calendar.replace_time(datetime.date(2024, 1, 3), 10, 0),
            )
        )


class _CrossT1Strategy(BaseStrategy):
    """Two-day 30m cross schedule, using the shipped T+1 sellable-shares rule."""

    BAR_INTERVAL = "30m"

    def __init__(self, broker: Any, config: dict[str, Any] | None = None) -> None:
        super().__init__(broker, config or {})
        self.events: list[str] = []

    async def on_bar(self, tm: datetime.datetime) -> None:
        from quantide.strategies.example.ml_30m_smoke import LightGBM30mSmokeStrategy

        asset = "000001.SZ"
        position = self.broker.positions.get(asset) if hasattr(self.broker, "positions") else None
        sellable = LightGBM30mSmokeStrategy._sellable_shares(position)
        if tm.date() == datetime.date(2024, 1, 2) and tm.time() == datetime.time(10, 0):
            # Day 1 10:00 golden cross: open the position.
            await self.broker.buy(asset, 100, 0, tm)
            self.events.append("buy")
            return
        if position is None or sellable <= 0:
            # Day 1 11:30 death cross: the same-day lot is T+1 locked, so the
            # strategy must not even call ``sell`` (which would raise).
            return
        await self.broker.sell(asset, sellable, 0, tm)
        self.events.append(f"sell:{int(sellable)}")


def test_30m_real_broker_respects_t_plus_1_across_two_days(
    tmp_path, loaded_calendar, monkeypatch
):
    """T+1 is enforced by the real minute broker, not just a fake stub."""
    db.init(":memory:")
    store = MinuteBarsStore(tmp_path / "minute30-t1", loaded_calendar)
    store.append_data(_minute_frame(datetime.date(2024, 1, 2)))
    store.append_data(_minute_frame(datetime.date(2024, 1, 3)))
    from quantide.data.models import minute_bars as minute_module

    monkeypatch.setattr(minute_module, "daily_bars", _TwoDayDailyAux())
    model = MinuteBars().connect(store)

    broker = BacktestBroker(
        bt_start=datetime.date(2024, 1, 2),
        bt_end=datetime.date(2024, 1, 4),
        portfolio_id="bt-30m-t1",
        data_feed=_MinuteAuxFeed(),
        minute_bars=model,
        match_level="minute",
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
    )
    strategy = _CrossT1Strategy(broker)

    async def drive() -> None:
        for day, times in (
            (datetime.date(2024, 1, 2), [(10, 0), (11, 30)]),
            (datetime.date(2024, 1, 3), [(10, 0)]),
        ):
            for hour, minute in times:
                tm = loaded_calendar.replace_time(day, hour, minute)
                # The real clock replay advances the broker before on_bar; that
                # is what unlocks yesterday's lots for T+1.
                broker.set_clock(tm)
                await strategy.on_bar(tm)

    asyncio.run(drive())

    assert strategy.events == ["buy", "sell:100"]
    day_one = [t for t in broker.query_trades() if t.tm.date() == datetime.date(2024, 1, 2)]
    day_two = [t for t in broker.query_trades() if t.tm.date() == datetime.date(2024, 1, 3)]
    assert [t.side for t in day_one] == [OrderSide.BUY]
    assert [t.side for t in day_two] == [OrderSide.SELL]
    assert day_two[0].shares == pytest.approx(100)
    assert "000001.SZ" not in broker.positions
