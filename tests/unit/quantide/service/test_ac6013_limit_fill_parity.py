"""AC-6013: a recorded fill must respect the order and the daily limit on both ends.

Every assertion reads the *persisted* trade rows (``db.trades_all``) from the
real ``BacktestBroker`` and the real ``PaperBroker`` for the same input, so the
two execution ends are compared by what they actually booked, not by a helper
or a mocked fill.  Expected prices are hand-computed literals; nothing here
derives them from the code under test.

A rejected backtest order is verified by its *specific* exception
(``LimitPrice`` / ``PriceNotMeet``); any other exception propagates so a
regression cannot be silently read as a normal rejection.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from quantide.core.enums import OrderSide
from quantide.core.errors import LimitPrice, PriceNotMeet
from quantide.data.models import Position
from quantide.data.sqlite import db
from quantide.service.backtest_broker import BacktestBroker
from quantide.service.sim_broker import PaperBroker
from tests.unit.quantide.service import test_ac6013_tick_slippage as fixture

BUY = OrderSide.BUY.value
SELL = OrderSide.SELL.value


def _backtest(*, open_: float, up: float, down: float, slippage: float) -> BacktestBroker:
    return BacktestBroker(
        bt_start=fixture.DAY,
        bt_end=dt.date(2024, 1, 10),
        portfolio_id="bt",
        data_feed=fixture._Feed(open_=open_, up=up, down=down),
        principal=1_000_000,
        commission=0.0,
        stamp_duty=0.0,
        min_commission=0.0,
        transfer_fee=0.0,
        slippage=slippage,
    )


def _hold(broker, *, open_: float) -> None:
    broker._positions[fixture.ASSET] = Position(
        portfolio_id=broker.portfolio_id,
        dt=dt.date(2024, 1, 1),
        asset=fixture.ASSET,
        shares=100,
        price=open_,
        avail=100,
        mv=open_ * 100,
        profit=0.0,
    )


def _rows(portfolio_id: str) -> list[tuple[int, float]]:
    return [(row["side"], round(row["price"], 4)) for row in db.trades_all(portfolio_id).to_dicts()]


async def _paper_order(
    paper: PaperBroker,
    *,
    open_: float,
    up: float,
    down: float,
    side: OrderSide,
    limit: float,
    timeout: float = 1.0,
) -> None:
    if side == OrderSide.SELL:
        _hold(paper, open_=open_)
    call = (
        paper.buy(fixture.ASSET, 100, price=limit, timeout=timeout)
        if side == OrderSide.BUY
        else paper.sell(fixture.ASSET, 100, price=limit, timeout=timeout)
    )
    pending = asyncio.create_task(call)
    await asyncio.sleep(0)
    await fixture._publish(paper, open_, up=up, down=down)
    await pending


async def _run_both(
    *,
    open_: float,
    up: float = 11.0,
    down: float = 9.0,
    slippage: float,
    side: OrderSide,
    limit: float,
) -> tuple[BaseException | None, list[tuple[int, float]], list[tuple[int, float]]]:
    """Drive the same order through both real brokers.

    Returns ``(backtest_exception, backtest_rows, paper_rows)``.  Only the two
    documented rejection types are captured; anything else propagates so a real
    backtest fault is never mistaken for a legitimate refusal.
    """
    previous = db.db_path
    try:
        db.init(":memory:")
        bt = _backtest(open_=open_, up=up, down=down, slippage=slippage)
        if side == OrderSide.SELL:
            _hold(bt, open_=open_)
        bt_exc: BaseException | None = None
        try:
            if side == OrderSide.BUY:
                await bt.buy(fixture.ASSET, 100, limit, fixture._dt(9, 30))
            else:
                await bt.sell(fixture.ASSET, 100, limit, fixture._dt(9, 30))
        except (LimitPrice, PriceNotMeet) as exc:
            bt_exc = exc
        bt_rows = _rows("bt")

        db.init(":memory:")
        paper = PaperBroker(
            portfolio_id="paper",
            principal=1_000_000,
            market_data=fixture._MarketData(),  # type: ignore[arg-type]
            slippage=slippage,
        )
        try:
            await _paper_order(paper, open_=open_, up=up, down=down, side=side, limit=limit)
        finally:
            paper.close()
        paper_rows = _rows("paper")
        return bt_exc, bt_rows, paper_rows
    finally:
        db.close()
        if previous:
            db.init(previous)


async def test_tick_rounded_buys_cannot_print_above_the_fixed_limit(calendar, tmp_path):
    previous = db.db_path
    db.init(tmp_path / "limit-parity.db")
    paper = None
    try:
        bt = BacktestBroker(
            bt_start=fixture.DAY,
            bt_end=dt.date(2024, 1, 10),
            portfolio_id="fixed-bt",
            data_feed=fixture._Feed(),
            principal=1_000_000,
            slippage=0.002,
        )
        paper = PaperBroker(
            portfolio_id="fixed-paper",
            principal=1_000_000,
            market_data=fixture._MarketData(),
            slippage=0.002,
        )
        await bt.buy(fixture.ASSET, 100, 10.52, fixture._dt(9, 30))
        pending = asyncio.create_task(paper.buy(fixture.ASSET, 100, price=10.52, timeout=1.0))
        await asyncio.sleep(0)
        await fixture._publish(paper, 10.50)
        await pending
        # 10.50 * 1.002 = 10.521 -> 10.53 before the order's 10.52 cap.
        for portfolio in ("fixed-bt", "fixed-paper"):
            rows = db.trades_all(portfolio).to_dicts()
            assert [(row["side"], row["price"]) for row in rows] == [
                (OrderSide.BUY.value, 10.52)
            ], portfolio
    finally:
        if paper is not None:
            paper.close()
        db.close()
        if previous:
            db.init(previous)


@pytest.mark.asyncio
async def test_sell_mirror_cannot_print_below_the_fixed_limit(calendar):
    """The sell mirror: 10.50 × 0.998 = 10.479 → 10.47, capped up to the 10.48 limit."""
    bt_exc, bt_rows, paper_rows = await _run_both(
        open_=10.50, slippage=0.002, side=OrderSide.SELL, limit=10.48
    )
    assert bt_exc is None
    assert bt_rows == [(SELL, 10.48)]
    assert paper_rows == [(SELL, 10.48)]


@pytest.mark.asyncio
async def test_a_limit_on_the_wrong_side_books_no_trade_on_either_end(calendar):
    """A buy limit below the quote and a sell limit above it must not fill."""
    buy_exc, buy_bt, buy_paper = await _run_both(
        open_=10.50, slippage=0.002, side=OrderSide.BUY, limit=10.49
    )
    assert isinstance(buy_exc, PriceNotMeet)
    assert buy_bt == []
    assert buy_paper == []

    sell_exc, sell_bt, sell_paper = await _run_both(
        open_=10.50, slippage=0.002, side=OrderSide.SELL, limit=10.51
    )
    assert isinstance(sell_exc, PriceNotMeet)
    assert sell_bt == []
    assert sell_paper == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "open_", "slippage", "side", "limit", "expected"),
    [
        # Positive slippage on a market order still rounds onto the tick.
        ("market buy +0.2%", 10.50, 0.002, OrderSide.BUY, 0, [(BUY, 10.53)]),
        ("market sell +0.2%", 10.50, 0.002, OrderSide.SELL, 0, [(SELL, 10.47)]),
        # Negative slippage is not a reward: the raw price is kept.
        ("market buy -0.2%", 10.50, -0.002, OrderSide.BUY, 0, [(BUY, 10.50)]),
        ("market sell -0.2%", 10.50, -0.002, OrderSide.SELL, 0, [(SELL, 10.50)]),
        # A non-binding limit lets the tick-rounded slipped price stand.
        ("buy limit above slip", 10.50, 0.002, OrderSide.BUY, 10.60, [(BUY, 10.53)]),
        ("sell limit below slip", 10.50, 0.002, OrderSide.SELL, 10.40, [(SELL, 10.47)]),
        # Half-tick base: 10.005 × 1.001 = 10.015005 -> buy 10.02, sell 9.99.
        ("half-tick market buy", 10.005, 0.001, OrderSide.BUY, 0, [(BUY, 10.02)]),
        ("half-tick market sell", 10.005, 0.001, OrderSide.SELL, 0, [(SELL, 9.99)]),
        # Three-decimal quote: 10.505 × 1.001 = 10.515505 -> buy 10.52, sell 10.49.
        ("3dp quote market buy", 10.505, 0.001, OrderSide.BUY, 0, [(BUY, 10.52)]),
        ("3dp quote market sell", 10.505, 0.001, OrderSide.SELL, 0, [(SELL, 10.49)]),
    ],
)
async def test_backtest_and_paper_book_the_same_fill(
    calendar, case, open_, slippage, side, limit, expected
):
    """Both ends must persist the identical hand-computed tick price."""
    bt_exc, bt_rows, paper_rows = await _run_both(
        open_=open_, slippage=slippage, side=side, limit=limit
    )
    assert bt_exc is None, case
    assert bt_rows == expected, case
    assert paper_rows == expected, case


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "open_", "slipped"),
    [
        # 10.95 × 1.01 = 11.0595 -> 11.06, strictly above the 11.0 up-limit.
        (OrderSide.BUY, 10.95, 11.06),
        # 9.05 × 0.99 = 8.9595 -> 8.95, strictly below the 9.0 down-limit.
        (OrderSide.SELL, 9.05, 8.95),
    ],
)
async def test_a_slipped_price_past_the_daily_band_books_no_trade_on_either_end(
    calendar, side, open_, slipped
):
    """A slipped price strictly beyond a known valid band is not a printable fill.

    The backtest refuses with ``LimitPrice``; paper must skip the same match and
    book nothing instead of printing a price outside the daily band.
    """
    bt_exc, bt_rows, paper_rows = await _run_both(
        open_=open_, up=11.0, down=9.0, slippage=0.01, side=side, limit=0
    )
    assert isinstance(bt_exc, LimitPrice)
    assert bt_rows == []
    assert paper_rows == []
    # Guard the hand-computed boundary so the case cannot drift off the band.
    assert (side == OrderSide.BUY and slipped > 11.0) or (side == OrderSide.SELL and slipped < 9.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "side", "open_", "up", "down", "expected"),
    [
        # Buy is bounded only by up_limit: a known up-limit still rejects a
        # crossing buy even when down_limit is missing (0.0).
        ("buy capped by known up", OrderSide.BUY, 10.95, 11.0, 0.0, []),
        # A buy with only down_limit known is not capped and fills through.
        ("buy unbounded by missing up", OrderSide.BUY, 10.95, 0.0, 9.0, [(BUY, 11.06)]),
        # Sell is bounded only by down_limit: a known down-limit still rejects a
        # crossing sell even when up_limit is missing.
        ("sell floored by known down", OrderSide.SELL, 9.05, 0.0, 9.0, []),
        # A sell with only up_limit known is not floored and fills through.
        ("sell unbounded by missing down", OrderSide.SELL, 9.05, 11.0, 0.0, [(SELL, 8.95)]),
    ],
)
async def test_daily_band_is_enforced_per_side_not_all_or_nothing(
    calendar, case, side, open_, up, down, expected
):
    """The band check uses only *this side's* limit; the opposite limit is ignored.

    This pins the corrected docstring: a missing opposite limit does not disable
    the check.  A buy with a known ``up_limit`` is still capped even if
    ``down_limit`` is absent, and a sell with a known ``down_limit`` is still
    floored even if ``up_limit`` is absent.  When this side's own limit is the
    missing one, the quote falls through and books the slipped price.
    """
    previous = db.db_path
    db.init(":memory:")
    paper = PaperBroker(
        portfolio_id="per-side",
        principal=1_000_000,
        market_data=fixture._MarketData(),  # type: ignore[arg-type]
        slippage=0.01,
    )
    try:
        await _paper_order(paper, open_=open_, up=up, down=down, side=side, limit=0)
        assert _rows("per-side") == expected, case
    finally:
        paper.close()
        db.close()
        if previous:
            db.init(previous)


@pytest.mark.asyncio
async def test_paper_keeps_the_order_live_after_skipping_a_band_crossing(calendar):
    """Skipping one illegal match must not cancel the order for later legal quotes."""
    previous = db.db_path
    db.init(":memory:")
    paper = PaperBroker(
        portfolio_id="live",
        principal=1_000_000,
        market_data=fixture._MarketData(),  # type: ignore[arg-type]
        slippage=0.01,
    )
    try:
        pending = asyncio.create_task(paper.buy(fixture.ASSET, 100, price=0, timeout=2.0))
        await asyncio.sleep(0)
        # 10.95 × 1.01 -> 11.06 > 11.0: the match is skipped, no trade booked.
        await fixture._publish(paper, 10.95, up=11.0, down=9.0)
        assert _rows("live") == []
        assert fixture.ASSET in paper._active_orders  # the order is still working
        # 10.80 × 1.01 = 10.908 -> 10.91, inside the band: the order fills here.
        await fixture._publish(paper, 10.80, up=11.0, down=9.0)
        await pending
        assert _rows("live") == [(BUY, 10.91)]
    finally:
        paper.close()
        db.close()
        if previous:
            db.init(previous)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "open_", "boundary"),
    [
        (OrderSide.BUY, 10.89, 11.0),  # 10.89 × 1.01 = 10.9989 -> 11.00 (== up)
        (OrderSide.SELL, 9.10, 9.0),  # 9.10 × 0.99 = 9.009 -> 9.00 (== down)
    ],
)
async def test_inside_market_reference_can_slip_to_the_daily_band(
    calendar, side, open_, boundary
):
    """The traded market reference is inside the band; only the modeled price touches it."""
    bt_exc, bt_rows, paper_rows = await _run_both(
        open_=open_, up=11.0, down=9.0, slippage=0.01, side=side, limit=0
    )
    assert bt_exc is None
    expected = [(BUY if side == OrderSide.BUY else SELL, boundary)]
    assert bt_rows == paper_rows == expected
