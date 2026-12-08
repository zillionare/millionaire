"""Regression probes for BT1-BT3 and BT9 (causal history and open accounting).

Each case is the single-variable counter-example from the 2026-12-08 core
execution audit, run against the real ``BacktestBroker`` and its SQLite
ledger.  Only the market feed is a synthetic frame; the broker, matching and
persistence paths are production code.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import shutil
from pathlib import Path

import polars as pl
import pytest

from quantide.core.strategy import BaseStrategy
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.runner import _BacktestNextOpenBrokerProxy
from tests.unit.quantide.service.test_backtest_broker import MockDataFeed, make_dt

ASSET = "000001.SZ"
DAY = dt.date(2024, 1, 2)
OPEN = make_dt(DAY, 9, 30)
LABEL = make_dt(DAY, 10, 0)


class _MinuteFeed:
    def __init__(self, frame: pl.DataFrame) -> None:
        self.frame = frame

    def get_bars_in_range(self, *_args, **_kwargs) -> pl.DataFrame:
        return self.frame


def _frame(close: float, *, volume: float = 20.0) -> pl.DataFrame:
    """One 10:00 minute bucket: open 10, close varies with the target bar."""
    return pl.DataFrame(
        [
            {
                "date": LABEL.replace(tzinfo=None),
                "asset": ASSET,
                "open": 10.0,
                "low": 9.0,
                "high": 11.0,
                "close": close,
                "price": 10.0,
                "volume": volume,
                "up_limit": 11.0,
                "down_limit": 9.0,
                "tm": LABEL,
            }
        ]
    )


def _broker(
    portfolio: str, frame: pl.DataFrame, *, principal: float = 10_000, match_level: str = "minute"
) -> BacktestBroker:
    feed = MockDataFeed()
    feed.match_data = frame
    return BacktestBroker(
        DAY,
        dt.date(2024, 1, 5),
        portfolio,
        feed,
        principal=principal,
        commission=0.0,
        stamp_duty=0.0,
        transfer_fee=0.0,
        min_commission=0.0,
        slippage=0.0,
        match_level=match_level,
        minute_bars=_MinuteFeed(frame),
    )


def _buy_next_open(broker: BacktestBroker, shares: int, price: float = 0.0):
    return asyncio.run(
        broker.buy(ASSET, shares, price, OPEN, fill_timing="next_open", match_time=LABEL)
    )


@pytest.fixture(autouse=True)
def _fresh_ledger(tmp_path: Path, asset_dir: Path):
    calendar.load(asset_dir / "baseline_calendar.parquet", fetch_missing=False)
    db.init(tmp_path / "ledger.db")
    yield


# --- BT2: a next-open limit is judged on the open, not the later close -------


@pytest.mark.parametrize("close", [9.8, 10.2])
def test_next_open_limit_fill_ignores_the_bars_later_close(close: float) -> None:
    broker = _broker(f"bt2-{close}", _frame(close))
    result = _buy_next_open(broker, 100, price=10.0)
    assert result.trades[0].shares == 100
    assert result.trades[0].price == pytest.approx(10.0)


# --- BT3: an open fill is valued at the open, not the future close -----------


@pytest.mark.parametrize("close", [9.8, 10.2])
def test_next_open_fill_marks_the_holding_at_the_open(close: float) -> None:
    broker = _broker(f"bt3-{close}", _frame(close))
    _buy_next_open(broker, 100)
    # Cash 10,000 - 100 x 10 = 9,000; holding marked at the 10.0 open.
    assert broker.total_asset() == pytest.approx(10_000.0)


@pytest.mark.parametrize("close", [9.8, 10.2])
def test_daily_next_open_fill_equity_ignores_the_session_close(close: float) -> None:
    feed_frame = pl.DataFrame(
        {
            "date": [DAY],
            "open": [10.0],
            "close": [close],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )
    broker = _broker(f"bt3d-{close}", feed_frame, match_level="day")
    _buy_next_open(broker, 100)
    assert broker.total_asset() == pytest.approx(10_000.0)


# --- BT1: history never reads past the virtual clock ------------------------


def _seed_daily_history(root: Path) -> None:
    calendar_path = root / "calendar.parquet"
    if not calendar_path.exists():
        shutil.copyfile("tests/assets/baseline_calendar.parquet", calendar_path)
    calendar.load(calendar_path, fetch_missing=False)
    daily_bars.connect(root / "bars", calendar_path, fetch_missing=False)
    rows = [
        {"date": day, "asset": ASSET, "close": close, "open": 10.0, "high": close, "low": 9.0}
        for day, close in (
            (dt.date(2023, 12, 29), 9.0),
            (DAY, 10.0),
            (dt.date(2024, 1, 3), 11.0),
            (dt.date(2024, 12, 31), 99.0),
        )
    ]
    daily_bars.append_data(pl.DataFrame(rows))


def test_get_bars_never_returns_a_bar_after_the_virtual_clock(tmp_path: Path) -> None:
    _seed_daily_history(tmp_path)
    broker = BacktestBroker(DAY, dt.date(2024, 1, 5), "bt1", daily_bars)
    broker.set_clock(make_dt(DAY, 10, 0))
    strategy = BaseStrategy(broker, {})
    strategy._current_time = make_dt(DAY, 10, 0)

    for result in (
        strategy.get_bars(ASSET, 1),
        strategy.get_bars(ASSET, 1, end_dt=make_dt(DAY, 10, 0)),
        strategy.get_bars(ASSET, 1, end_dt=make_dt(dt.date(2024, 1, 3), 15, 0)),
    ):
        assert result["date"].to_list() == [dt.date(2023, 12, 29)]
        assert result["close"].to_list() == [9.0]


def test_get_bars_reads_the_current_session_after_its_close(tmp_path: Path) -> None:
    _seed_daily_history(tmp_path)
    broker = BacktestBroker(DAY, dt.date(2024, 1, 5), "bt1-close", daily_bars)
    broker.set_clock(make_dt(DAY, 15, 0))
    frame = BaseStrategy(broker, {}).get_bars(ASSET, 1, end_dt=make_dt(DAY, 15, 0))
    assert frame["date"].to_list() == [DAY]


# --- BT9: the public strategy order path survives the next-open flush -------


def test_public_strategy_buy_enqueues_and_flushes_without_duplicate_order_time() -> None:
    frame = _frame(10.0, volume=40.0)
    broker = _broker("bt9", frame)
    proxy = _BacktestNextOpenBrokerProxy(broker, mark_next_open=True)

    async def scenario() -> list:
        strategy = BaseStrategy(proxy, {})
        await strategy.buy(ASSET, 100, price=10.0)
        await strategy.buy(ASSET, 100, price=10.0)
        await proxy.flush(OPEN, match_time=LABEL)
        return proxy.pending

    pending = asyncio.run(scenario())
    assert pending == []
    orders = db.orders_all("bt9")
    assert orders.height == 2
    # BT7: a filled order reports its status and filled quantity, not UNREPORTED.
    assert set(orders["status"].to_list()) == {56}  # SUCCEEDED
    assert set(orders["filled"].to_list()) == {100.0}
