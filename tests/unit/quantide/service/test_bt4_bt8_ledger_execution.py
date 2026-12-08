"""Regression probes for BT4-BT8 (cash, quantity, liquidity, order, atomicity).

These replay the 2026-12-08 audit's single-variable counter-examples against
the real ``BacktestBroker`` and a temporary SQLite ledger.  Only the market feed
is a synthetic frame; matching, accounting and persistence are production code.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from unittest.mock import patch

import polars as pl
import pytest

from quantide.core.enums import OrderStatus
from quantide.core.errors import InsufficientCash, InsufficientPosition, NoDataForMatch
from quantide.data.models.calendar import calendar
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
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


def _minute_frame(*, close: float = 10.0, volume: float = 20.0) -> pl.DataFrame:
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


def _day_frame(close: float = 10.0) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [DAY],
            "open": [10.0],
            "close": [close],
            "up_limit": [11.0],
            "down_limit": [9.0],
        }
    )


def _broker(
    portfolio: str,
    frame: pl.DataFrame,
    *,
    principal: float = 10_000,
    match_level: str = "minute",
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


def _buy(broker: BacktestBroker, shares: int, price: float = 0.0):
    return asyncio.run(
        broker.buy(ASSET, shares, price, OPEN, fill_timing="next_open", match_time=LABEL)
    )


@pytest.fixture(autouse=True)
def _fresh_ledger(tmp_path: Path, asset_dir: Path):
    calendar.load(asset_dir / "baseline_calendar.parquet", fetch_missing=False)
    db.init(tmp_path / "ledger.db")
    yield


# --- BT4: the minute path may not overdraw cash -----------------------------


def test_minute_buy_beyond_cash_is_refused_and_ledger_untouched() -> None:
    broker = _broker("bt4", _minute_frame(), principal=1_000)
    with pytest.raises(InsufficientCash):
        _buy(broker, 200)
    assert broker.cash == pytest.approx(1_000)
    assert db.query_assets("bt4")["cash"].to_list() == [1_000]


def test_minute_buy_exactly_affordable_succeeds() -> None:
    broker = _broker("bt4-ok", _minute_frame(), principal=1_000)
    result = _buy(broker, 100)
    assert result.trades[0].shares == 100
    assert broker.cash == pytest.approx(0.0)


# --- BT5: a negative sell is rejected, not turned into a short -------------


def test_negative_sell_is_rejected_without_changing_the_account() -> None:
    broker = _broker("bt5", _day_frame(), match_level="day")
    _buy(broker, 100)
    # T+1 settlement happens when the clock advances; the rejected sell must
    # change nothing relative to that settled state.
    with pytest.raises(InsufficientPosition):
        asyncio.run(broker.sell(ASSET, -100, 10.0, make_dt(dt.date(2024, 1, 3), 9, 30)))
    pos = broker.positions[ASSET]
    assert (pos.shares, pos.avail) == (100, 100)
    assert broker.cash == pytest.approx(9_000)


def test_negative_buy_is_rejected() -> None:
    from quantide.core.errors import InsufficientAmount

    broker = _broker("bt5-buy", _day_frame(), match_level="day")
    with pytest.raises(InsufficientAmount):
        _buy(broker, -100)


# --- BT6: one bar's volume is a shared, non-reusable liquidity budget ------


def test_two_orders_share_one_bars_liquidity() -> None:
    # One lot (100 shares) of volume on the only bar.
    broker = _broker("bt6", _minute_frame(volume=1.0))
    first = _buy(broker, 100)
    assert first.trades[0].shares == 100
    with pytest.raises(NoDataForMatch):
        _buy(broker, 100)
    trades = db.trades_all("bt6")
    assert float(trades["shares"].sum()) == 100.0


def test_rejected_minute_fill_does_not_consume_the_bar_budget() -> None:
    """BT6/BT8: a fill rejected after matching must not leak bar liquidity.

    A slippage/limit rejection happens *after* `_match_shares` has planned the
    fill. If the budget were consumed before the fill committed, a retry in the
    same bar would see less (or no) volume. The rejected attempt must leave the
    budget intact so the same-bar retry can still use the full volume.  The
    post-match refusal is injected on the real broker's fill-price step.
    """
    from quantide.core.errors import LimitPrice

    broker = _broker("bt6-retry", _minute_frame(volume=1.0))
    with patch.object(broker, "_minute_fill_price", side_effect=LimitPrice(ASSET, 10.0)):
        with pytest.raises(LimitPrice):
            _buy(broker, 100)
    result = _buy(broker, 100)
    assert result.trades[0].shares == 100


def test_injected_sqlite_failure_does_not_consume_the_bar_budget() -> None:
    """BT6/BT8: a failed ledger write rolls back the planned liquidity too."""
    broker = _broker("bt6-write", _minute_frame(volume=1.0))
    with patch.object(db, "save_backtest_fill", side_effect=OSError("controlled")):
        with pytest.raises(OSError):
            _buy(broker, 100)
    # Same bar, real write: the whole lot is still available.
    result = _buy(broker, 100)
    assert result.trades[0].shares == 100


# --- BT7: order status and filled quantity match the fill facts -----------


def test_full_fill_marks_the_order_succeeded_with_filled_shares() -> None:
    broker = _broker("bt7", _day_frame(), match_level="day")
    result = _buy(broker, 100)
    order = db.get_order(result.qt_oid)
    assert order is not None
    assert order.status is OrderStatus.SUCCEEDED
    assert order.filled == 100.0


def test_rejected_order_marks_the_order_junk_with_zero_filled() -> None:
    broker = _broker("bt7-junk", _day_frame(), principal=500, match_level="day")
    with pytest.raises(InsufficientCash):
        _buy(broker, 100)
    order = db.get_orders(portfolio_id="bt7-junk").row(-1, named=True)
    assert order["status"] == OrderStatus.JUNK.value
    assert order["filled"] == 0.0


# --- BT8: a failed write leaves no half-booked fill ------------------------


def test_failed_fill_write_rolls_back_memory_and_ledger() -> None:
    broker = _broker("bt8", _day_frame(), match_level="day")
    with patch.object(db, "save_backtest_fill", side_effect=OSError("controlled failure")):
        with pytest.raises(OSError):
            _buy(broker, 100)
    assert broker.cash == pytest.approx(10_000)
    assert ASSET not in broker.positions
    assert db.trades_all("bt8").height == 0
    assert db.query_assets("bt8")["cash"].to_list() == [10_000]
