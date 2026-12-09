"""End-of-session marking: every holding is valued at the session's raw close.

A next-open fill only knows the opening price when it is booked, so the fill-day
asset snapshot is provisional.  Once the clock leaves that session (or the run
reaches its final session) the raw close exists and must replace those marks for
every held asset — freshly bought and untouched alike — without inventing a
quote for a suspended holding.  These probes drive the real ``BacktestBroker``
snapshot path and its SQLite ledger; only the market feed is synthetic.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from quantide.core.strategy import BaseStrategy
from quantide.data.models.calendar import calendar
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.runner import BacktestRunner
from tests.unit.quantide.service.test_backtest_broker import MockDataFeed, make_dt

ASSET_A = "000001.SZ"
ASSET_B = "600036.SH"
DAY1 = dt.date(2024, 1, 2)
DAY2 = dt.date(2024, 1, 3)
DAY3 = dt.date(2024, 1, 4)


@pytest.fixture(autouse=True)
def _fresh_ledger(tmp_path: Path, asset_dir: Path):
    calendar.load(asset_dir / "baseline_calendar.parquet", fetch_missing=False)
    db.init(tmp_path / "eod.db")
    yield


def _feed(open_price: float = 10.0, close_price: float = 10.4) -> MockDataFeed:
    feed = MockDataFeed()
    feed.match_data = pl.DataFrame(
        {
            "date": [DAY1],
            "open": [open_price],
            "close": [close_price],
            "up_limit": [open_price * 2],
            "down_limit": [open_price * 0.5],
        }
    )
    return feed


def _closes(rows: list[tuple[dt.date, str, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        [{"dt": day, "asset": asset, "close": close, "factor": 1.0} for day, asset, close in rows]
    )


def _broker(portfolio: str, feed: MockDataFeed, end: dt.date = DAY3) -> BacktestBroker:
    return BacktestBroker(
        DAY1,
        end,
        portfolio,
        feed,
        principal=100_000,
        commission=0.0,
        stamp_duty=0.0,
        transfer_fee=0.0,
        min_commission=0.0,
        slippage=0.0,
    )


def _buy_next_open(broker: BacktestBroker, asset: str, shares: int) -> None:
    """Book a queued next-open fill: priced *and marked* at the session open."""
    asyncio.run(
        broker.buy(
            asset,
            shares,
            price=0,
            order_time=make_dt(DAY1, 9, 30),
            fill_timing="next_open",
            match_time=make_dt(DAY1, 9, 30),
        )
    )


def _asset(portfolio: str, day: dt.date):
    record = db.get_asset(portfolio_id=portfolio, dt=day)
    assert record is not None
    return record


def test_fresh_next_open_buy_is_remeasured_at_the_session_close() -> None:
    """The fill-day snapshot drops the open mark for the raw close on transition."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes([(DAY1, ASSET_A, 10.4), (DAY2, ASSET_A, 10.1)])
    broker = _broker("eod-fresh", feed)
    _buy_next_open(broker, ASSET_A, 1_000)

    # Finance at the fill: cash pays the 10.0 open, holding is marked there too.
    assert broker.cash == pytest.approx(90_000.0)
    assert broker.total_asset() == pytest.approx(100_000.0)

    broker.set_clock(make_dt(DAY2, 9, 30))

    settled = _asset("eod-fresh", DAY1)
    assert settled.cash == pytest.approx(90_000.0)
    assert settled.market_value == pytest.approx(1_000 * 10.4)
    assert settled.total == pytest.approx(90_000.0 + 1_000 * 10.4)
    position = db.get_positions(dt=DAY1, portfolio_id="eod-fresh").row(0, named=True)
    assert position["mv"] == pytest.approx(1_000 * 10.4)
    # The fill-day snapshot was written while the buy was still T+1 frozen.
    assert position["avail"] == pytest.approx(0)
    assert broker.cash == pytest.approx(90_000.0)


def test_no_trade_session_still_marks_the_untouched_holding_at_close() -> None:
    """A held asset with no fill that day is re-marked on the next transition."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes(
        [(DAY1, ASSET_A, 10.4), (DAY2, ASSET_A, 11.0), (DAY3, ASSET_A, 11.2)]
    )
    broker = _broker("eod-idle", feed)
    _buy_next_open(broker, ASSET_A, 1_000)
    broker.set_clock(make_dt(DAY2, 9, 30))
    assert _asset("eod-idle", DAY1).market_value == pytest.approx(1_000 * 10.4)

    # No trade on DAY2: the day transition alone must settle DAY2 at its close.
    broker.set_clock(make_dt(DAY3, 9, 30))
    settled = _asset("eod-idle", DAY2)
    assert settled.cash == pytest.approx(90_000.0)
    assert settled.market_value == pytest.approx(1_000 * 11.0)
    assert settled.total == pytest.approx(90_000.0 + 1_000 * 11.0)


def test_multiple_assets_are_each_marked_at_their_own_close() -> None:
    """Fresh and untouched holdings in one session settle at their own closes."""
    feed = _feed(open_price=10.0, close_price=10.4)
    broker = _broker("eod-multi", feed)
    _buy_next_open(broker, ASSET_A, 1_000)
    broker.set_clock(make_dt(DAY2, 9, 30))

    # A second asset fills at DAY2's open, while asset A is untouched.
    feed.match_data = pl.DataFrame(
        {
            "date": [DAY2],
            "open": [20.0],
            "close": [20.6],
            "up_limit": [40.0],
            "down_limit": [10.0],
        }
    )
    asyncio.run(
        broker.buy(
            ASSET_B,
            500,
            price=0,
            order_time=make_dt(DAY2, 9, 30),
            fill_timing="next_open",
            match_time=make_dt(DAY2, 9, 30),
        )
    )
    feed.close_factor_data = _closes(
        [
            (DAY1, ASSET_A, 10.4),
            (DAY2, ASSET_A, 10.9),
            (DAY2, ASSET_B, 20.6),
            (DAY3, ASSET_A, 11.0),
            (DAY3, ASSET_B, 20.8),
        ]
    )
    broker.set_clock(make_dt(DAY3, 9, 30))

    settled = _asset("eod-multi", DAY2)
    cash = 90_000.0 - 500 * 20.0
    expected_mv = 1_000 * 10.9 + 500 * 20.6
    assert settled.cash == pytest.approx(cash)
    assert settled.market_value == pytest.approx(expected_mv)
    assert settled.total == pytest.approx(cash + expected_mv)
    positions = {
        row["asset"]: row for row in db.get_positions(dt=DAY2, portfolio_id="eod-multi").to_dicts()
    }
    assert positions[ASSET_A]["mv"] == pytest.approx(1_000 * 10.9)
    assert positions[ASSET_B]["mv"] == pytest.approx(500 * 20.6)


def test_missing_close_keeps_the_prior_mark_and_invents_no_quote() -> None:
    """A suspended holding keeps its last mark; the snapshot is not corrupted."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes([(DAY1, ASSET_A, 10.4)])  # DAY2 has no quote
    broker = _broker("eod-suspended", feed)
    _buy_next_open(broker, ASSET_A, 1_000)
    broker.set_clock(make_dt(DAY2, 9, 30))
    assert _asset("eod-suspended", DAY1).market_value == pytest.approx(1_000 * 10.4)

    broker.set_clock(make_dt(DAY3, 9, 30))

    settled = _asset("eod-suspended", DAY2)
    # No DAY2 quote: the holding keeps DAY1's mark instead of a made-up price.
    assert settled.market_value == pytest.approx(1_000 * 10.4)
    assert settled.total == pytest.approx(90_000.0 + 1_000 * 10.4)


def test_final_session_marks_the_frozen_holding_at_its_close() -> None:
    """The last session has no following clock; liquidation must still mark it."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes([(DAY1, ASSET_A, 10.4)])
    broker = _broker("eod-final", feed, end=DAY1)
    # Buy on the final session: T+1 leaves avail at 0, so liquidation cannot sell.
    _buy_next_open(broker, ASSET_A, 1_000)
    assert broker.positions[ASSET_A].avail == pytest.approx(0.0)

    asyncio.run(broker.stop_backtest())

    final = _asset("eod-final", DAY1)
    assert final.cash == pytest.approx(90_000.0)
    assert final.market_value == pytest.approx(1_000 * 10.4)
    assert final.total == pytest.approx(90_000.0 + 1_000 * 10.4)
    assert ASSET_A in broker.positions


def test_settlement_preserves_fees_and_cost_basis() -> None:
    """Revaluation moves only the mark; fees already paid stay in cash and basis."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes([(DAY1, ASSET_A, 10.4), (DAY2, ASSET_A, 10.1)])
    broker = BacktestBroker(
        DAY1,
        DAY3,
        "eod-fees",
        feed,
        principal=100_000,
        commission=0.0005,
        stamp_duty=0.0,
        transfer_fee=0.0,
        min_commission=0.0,
        slippage=0.0,
    )
    _buy_next_open(broker, ASSET_A, 1_000)
    cost_basis = broker.positions[ASSET_A].price
    expected_cash = 100_000.0 - 1_000 * 10.0 - 10_000.0 * 0.0005
    assert broker.cash == pytest.approx(expected_cash)

    broker.set_clock(make_dt(DAY2, 9, 30))

    settled = _asset("eod-fees", DAY1)
    assert settled.cash == pytest.approx(expected_cash)
    assert broker.positions[ASSET_A].price == pytest.approx(cost_basis)
    assert broker.positions[ASSET_A].mv == pytest.approx(1_000 * 10.4)


class _RecordingStrategy(BaseStrategy):
    """Record the in-memory mark the real callback can read at each hook."""

    def __init__(self, broker: BacktestBroker) -> None:
        super().__init__(broker, {})
        self.closes: list[tuple[dt.datetime, float | None]] = []
        self.opens: list[tuple[dt.datetime, float | None]] = []

    def _mark(self) -> float | None:
        position = self.broker.positions.get(ASSET_A)
        return None if position is None else float(position.mv)

    async def on_day_close(self, tm: dt.datetime) -> None:
        self.closes.append((tm, self._mark()))

    async def on_day_open(self, tm: dt.datetime) -> None:
        self.opens.append((tm, self._mark()))


def _settled_runner_broker(portfolio: str) -> BacktestBroker:
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes(
        [(DAY1, ASSET_A, 10.4), (DAY2, ASSET_A, 11.0), (DAY3, ASSET_A, 11.2)]
    )
    return _broker(portfolio, feed)


def test_day_close_callback_reads_the_settled_close_mark() -> None:
    """The real 15:30 close callback must see the session's close mark, not the fill."""
    broker = _settled_runner_broker("eod-callback-close")
    _buy_next_open(broker, ASSET_A, 1_000)
    strategy = _RecordingStrategy(broker)
    runner = BacktestRunner()

    asyncio.run(runner._handle_day_switch(strategy, broker, DAY2, DAY1))

    close_tm, mark = strategy.closes[0]
    assert close_tm.date() == DAY1
    assert mark == pytest.approx(1_000 * 10.4)
    # The next day's open callback already carries the settled DAY1 mark forward,
    # and never the future DAY2 close (11.0).
    open_tm, open_mark = strategy.opens[0]
    assert open_tm.date() == DAY2
    assert open_mark == pytest.approx(1_000 * 10.4)


def test_open_callback_does_not_leak_the_previous_sessions_pending_close() -> None:
    """Entering the final session, an un-settled buy is still at its own fill (open)."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes(
        [(DAY1, ASSET_A, 10.4), (DAY2, ASSET_A, 11.0), (DAY3, ASSET_A, 11.2)]
    )
    broker = _broker("eod-callback-open", feed)
    _buy_next_open(broker, ASSET_A, 1_000)
    strategy = _RecordingStrategy(broker)
    runner = BacktestRunner()

    asyncio.run(runner._handle_day_switch(strategy, broker, DAY2, DAY1))

    # DAY1 is settled for the close callback; the DAY2 open must not invent the
    # DAY2 close (11.0) — it can only see what the DAY1 settlement left (10.4).
    assert strategy.opens[0][1] == pytest.approx(1_000 * 10.4)


def test_close_last_day_settles_before_the_final_callback_without_a_duplicate_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final session is settled exactly once, before its close callback."""
    feed = _feed(open_price=10.0, close_price=10.4)
    feed.close_factor_data = _closes([(DAY1, ASSET_A, 10.4)])
    broker = _broker("eod-callback-final", feed, end=DAY1)
    _buy_next_open(broker, ASSET_A, 1_000)
    strategy = _RecordingStrategy(broker)
    runner = BacktestRunner()
    writes: list[dt.date] = []
    original = db.save_portfolio_snapshot

    def _counting_snapshot(asset, positions):
        writes.append(asset.dt)
        return original(asset, positions)

    monkeypatch.setattr(db, "save_portfolio_snapshot", _counting_snapshot)

    asyncio.run(runner._close_last_day(strategy, broker, DAY1))

    assert strategy.closes[0][1] == pytest.approx(1_000 * 10.4)
    assert writes == [DAY1]  # settled once; the callback itself writes nothing
