"""AC-6013 market-reference board eligibility on day, minute and paper brokers.

All three matchers use a real temporary SQLite file and assert the rows actually
persisted by the broker.  The order's limit is exactly the daily band: a market
reference inside the band may slip/round onto that price, while a market reference
already at the band is rejected before slippage.  A slipped fill still cannot
cross the effective band or the order's own limit.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any

import polars as pl
import pytest

from quantide.core.enums import OrderSide
from quantide.core.errors import LimitPrice
from quantide.data.models import Position
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.backtest_options import BacktestOptions
from quantide.service.sim_broker import PaperBroker
from tests.unit.quantide.service import test_ac6013_tick_slippage as fixture

BUY = OrderSide.BUY
SELL = OrderSide.SELL


class _OneMinuteBar:
    """A single real match bar whose close is the visible matching reference."""

    def __init__(self, side: OrderSide, reference: float, up: float, down: float) -> None:
        if side == BUY:
            low = min(reference, up - 0.01)
            high = max(reference, up)
        else:
            low = min(reference, down)
            high = max(reference, down + 0.01)
        self.frame = pl.DataFrame(
            {
                "date": [dt.datetime.combine(fixture.DAY, dt.time(9, 30))],
                "asset": [fixture.ASSET],
                "open": [reference],
                "high": [high],
                "low": [low],
                "close": [reference],
                "volume": [10_000.0],
                "amount": [reference * 1_000_000],
                "up_limit": [up],
                "down_limit": [down],
                "adjust": [1.0],
                "is_st": [False],
            }
        )

    def get_bars_in_range(self, start, end=None, assets=None, adjust=None, eager_mode=True):
        frame = self.frame
        if assets:
            frame = frame.filter(pl.col("asset").is_in(assets))
        return frame


def _trades(portfolio: str) -> list[tuple[int, float]]:
    return [
        (int(row["side"]), round(float(row["price"]), 4))
        for row in db.trades_all(portfolio).to_dicts()
    ]


def _hold(broker: Any, reference: float) -> None:
    broker._positions[fixture.ASSET] = Position(
        portfolio_id=broker.portfolio_id,
        dt=fixture.DAY,
        asset=fixture.ASSET,
        shares=100,
        price=reference,
        avail=100,
        mv=reference * 100,
        profit=0.0,
    )


def _backtest(
    *,
    portfolio: str,
    mode: str,
    side: OrderSide,
    reference: float,
    slippage: float,
    up: float,
    down: float,
):
    feed = fixture._Feed(open_=reference, close=reference, up=up, down=down)
    options = BacktestOptions(
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        match_level=mode,
        minute_bars=(_OneMinuteBar(side, reference, up, down) if mode == "minute" else None),
        slippage=slippage,
    )
    broker = BacktestBroker(
        bt_start=fixture.DAY,
        bt_end=dt.date(2024, 1, 10),
        portfolio_id=portfolio,
        data_feed=feed,
        options=options,
    )
    if side == SELL:
        _hold(broker, reference)
    return broker


async def _paper(
    *, portfolio: str, side: OrderSide, reference: float, slippage: float, up: float, down: float
) -> None:
    broker = PaperBroker(
        portfolio_id=portfolio,
        principal=1_000_000,
        market_data=fixture._MarketData(),  # type: ignore[arg-type]
        slippage=slippage,
    )
    if side == SELL:
        _hold(broker, reference)
    operation = (
        broker.buy(fixture.ASSET, 100, price=up, timeout=0.02)
        if side == BUY
        else broker.sell(fixture.ASSET, 100, price=down, timeout=0.02)
    )
    pending = asyncio.create_task(operation)
    await asyncio.sleep(0)
    await fixture._publish(broker, reference, up=up, down=down)
    try:
        await pending
    finally:
        broker.close()


@pytest.mark.parametrize(
    ("side", "reference", "slippage", "up", "down", "expected", "blocked_at"),
    [
        (BUY, 9.90, 0.0, 10.0, 9.0, 9.90, None),
        # 9.90 × 1.01 rounds to the 10.00 up-limit; the market itself is below it.
        (BUY, 9.90, 0.01, 10.0, 9.0, 10.00, None),
        # A current quote at the board is forbidden even with zero slippage.
        (BUY, 10.00, 0.0, 10.0, 9.0, None, 10.00),
        # Raw board reference wins over a distinct post-slippage price.
        (BUY, 10.00, 0.01, 10.0, 9.0, None, 10.00),
        # A genuine slipped cross remains forbidden.
        (BUY, 9.90, 0.02, 10.0, 9.0, None, 10.10),
        (SELL, 9.10, 0.0, 11.0, 9.0, 9.10, None),
        # 9.10 × 0.99 rounds to the 9.00 down-limit; the market itself is above it.
        (SELL, 9.10, 0.01, 11.0, 9.0, 9.00, None),
        # A current quote at the board is forbidden even with zero slippage.
        (SELL, 9.00, 0.0, 11.0, 9.0, None, 9.00),
        # Raw board reference wins over a distinct post-slippage price.
        (SELL, 9.00, 0.01, 11.0, 9.0, None, 9.00),
        # A genuine slipped cross remains forbidden.
        (SELL, 9.10, 0.02, 11.0, 9.0, None, 8.91),
    ],
)
@pytest.mark.asyncio
async def test_current_market_reference_controls_board_eligibility_on_all_three_paths(
    tmp_path,
    calendar,
    side: OrderSide,
    reference: float,
    slippage: float,
    up: float,
    down: float,
    expected: float | None,
    blocked_at: float | None,
) -> None:
    """The day, minute and paper matchers book the same allowed reference case."""
    previous = db.db_path
    db.init(tmp_path / "market-reference.sqlite")
    try:
        for mode in ("day", "minute"):
            portfolio = f"{mode}-{side.name}-{reference}-{slippage}"
            broker = _backtest(
                portfolio=portfolio,
                mode=mode,
                side=side,
                reference=reference,
                slippage=slippage,
                up=up,
                down=down,
            )
            error: LimitPrice | None = None
            try:
                if side == BUY:
                    await broker.buy(fixture.ASSET, 100, up, fixture._dt(9, 30))
                else:
                    await broker.sell(fixture.ASSET, 100, down, fixture._dt(9, 30))
            except LimitPrice as exc:
                error = exc
            rows = _trades(portfolio)
            if expected is None:
                assert isinstance(error, LimitPrice), (mode, side, reference, slippage)
                assert error.args[-1] == blocked_at, (mode, side, reference, slippage, error)
                assert rows == [], (mode, side, reference, slippage, rows)
            else:
                assert error is None, (mode, side, reference, slippage, error)
                assert rows == [(side.value, expected)], (mode, side, reference, slippage, rows)
            if rows:
                price = rows[0][1]
                assert down <= price <= up  # effective daily band

        paper_portfolio = f"paper-{side.name}-{reference}-{slippage}"
        await _paper(
            portfolio=paper_portfolio,
            side=side,
            reference=reference,
            slippage=slippage,
            up=up,
            down=down,
        )
        paper_rows = _trades(paper_portfolio)
        if expected is None:
            assert paper_rows == [], (side, reference, slippage, paper_rows)
        else:
            assert paper_rows == [(side.value, expected)], (
                side,
                reference,
                slippage,
                paper_rows,
            )
            price = paper_rows[0][1]
            if side == BUY:
                assert price <= up  # fixed order limit == daily up-limit
            else:
                assert price >= down  # fixed order limit == daily down-limit
    finally:
        db.close()
        if previous:
            db.init(previous)
