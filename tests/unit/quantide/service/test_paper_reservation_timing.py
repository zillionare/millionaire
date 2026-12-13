"""PM1/PM2 regressions: paper cash reservation and quote execution instants.

Every case drives the real ``PaperBroker`` through its public ``buy``/``sell``
surface and reads the durable SQLite facts, so a fix cannot pass by only
adjusting an in-memory helper.  Market snapshots are synthetic and local; no
external quote source is contacted.
"""

from __future__ import annotations

import asyncio
import datetime

import pytest

from quantide.core.enums import BidType, OrderSide
from quantide.core.errors import InsufficientCash
from quantide.data.models import Order
from quantide.data.sqlite import db
from quantide.service.sim_broker import PaperBroker

ASSET = "000001.SZ"
DAY = datetime.datetime(2024, 1, 2, 10, 0)


class _Clock:
    """Mutable simulated exchange clock shared by order entry and matching."""

    def __init__(self, now: datetime.datetime) -> None:
        self.current = now

    def now(self) -> datetime.datetime:
        return self.current


class _EmptyMarketData:
    def snapshot(self, symbols: list[str]) -> dict[str, object]:
        return {}


@pytest.fixture
def clock() -> _Clock:
    return _Clock(DAY)


def _broker(tmp_path, clock: _Clock, *, principal: float = 1100.0) -> PaperBroker:
    db.init(tmp_path / "paper.db")
    return PaperBroker(
        portfolio_id="paper",
        principal=principal,
        commission=0.0,
        stamp_tax=0.0,
        transfer_fee=0.0,
        min_commission=5.0,
        market_data=_EmptyMarketData(),  # type: ignore[arg-type]
        clock=clock,
        market_value_update_interval=0.0,
    )


def _pending_buy(broker: PaperBroker, shares: int, price: float, at: datetime.datetime):
    return asyncio.create_task(
        broker.buy(ASSET, shares, price=price, order_time=at, timeout=5.0)
    )


def _quote(broker: PaperBroker, price: float, *, at: datetime.datetime, volume: float) -> None:
    broker.on_quote(
        {
            ASSET: {
                "lastPrice": price,
                "volume": volume,
                "ts": at.isoformat(timespec="seconds"),
            }
        }
    )


@pytest.mark.asyncio
async def test_second_pending_buy_cannot_reuse_the_first_reservation(tmp_path, clock):
    """Two simultaneous 1,005-yuan orders against 1,100 cash: only one is accepted."""
    broker = _broker(tmp_path, clock)
    try:
        first = _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)

        with pytest.raises(InsufficientCash):
            await broker.buy(ASSET, 100, price=10.0, order_time=DAY, timeout=0.01)

        assert len(broker._active_orders[ASSET]) == 1
        _quote(broker, 10.0, at=DAY, volume=2)
        result = await first

        assert [trade.shares for trade in result.trades] == [100]
        assert broker.cash == pytest.approx(95.0)
        assert broker.cash >= 0
        assert db.get_asset(portfolio_id="paper").cash == pytest.approx(95.0)
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_cancelled_order_releases_its_reservation(tmp_path, clock):
    """A cancelled working buy frees its held cash for the next submission."""
    broker = _broker(tmp_path, clock)
    try:
        first = _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)
        order = broker._active_orders[ASSET][0]
        await broker.cancel_order(order.qtoid)
        cancelled = await first
        assert cancelled.trades == []

        second = _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)
        _quote(broker, 10.0, at=DAY, volume=2)
        result = await second

        assert [trade.shares for trade in result.trades] == [100]
        assert broker.cash == pytest.approx(95.0)
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_reload_restores_reservation_from_durable_order_extra(tmp_path, clock):
    """The reservation survives a restart, so reload cannot double-spend cash."""
    broker = _broker(tmp_path, clock)
    try:
        _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)
    finally:
        broker.close()

    loaded = PaperBroker.load(
        "paper", market_data=_EmptyMarketData(), clock=clock  # type: ignore[arg-type]
    )
    loaded.apply_fee_config(
        commission=0.0, stamp_tax=0.0, transfer_fee=0.0, min_commission=5.0
    )
    try:
        assert len(loaded._active_orders[ASSET]) == 1
        with pytest.raises(InsufficientCash):
            await loaded.buy(ASSET, 100, price=10.0, order_time=DAY, timeout=0.01)

        _quote(loaded, 10.0, at=DAY, volume=2)
        await asyncio.sleep(0)
        assert loaded.cash == pytest.approx(95.0)
        assert db.get_asset(portfolio_id="paper").cash == pytest.approx(95.0)
    finally:
        loaded.close()
        db.close()


@pytest.mark.asyncio
async def test_partial_fills_never_drive_cash_negative(tmp_path, clock):
    """Per-fill minimum commissions are bounded by actual cash, not the whole reserve."""
    broker = _broker(tmp_path, clock, principal=3005.0)
    try:
        order_task = _pending_buy(broker, 300, 10.0, DAY)
        await asyncio.sleep(0)
        _quote(broker, 10.0, at=DAY, volume=1)
        await asyncio.sleep(0)
        assert broker.cash == pytest.approx(2000.0)
        _quote(broker, 10.0, at=DAY, volume=1)
        assert broker.cash == pytest.approx(2000.0)  # identical cumulative snapshot
        _quote(broker, 10.0, at=DAY, volume=2)
        await asyncio.sleep(0)
        assert broker.cash == pytest.approx(995.0)
        _quote(broker, 10.0, at=DAY, volume=5)
        await asyncio.sleep(0)

        # A third lot would cost 1,005 against 995 left, so it is skipped
        # rather than driving cash negative; the order stays live.
        assert broker.cash >= 0
        trades = db.trades_all(portfolio_id="paper")
        assert sum(trades["shares"].to_list()) == 200
        assert trades["amount"].to_list() == [1000.0, 1000.0]
        assert broker.cash == pytest.approx(3005.0 - sum(trades["amount"].to_list()) - 10.0)
        assert ASSET in broker._active_orders
        await broker.cancel_order(broker._active_orders[ASSET][0].qtoid)
        await order_task
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_unpriced_market_buy_cannot_spend_more_than_cash(tmp_path, clock):
    """With no limit or quote the order reserves nothing and fills only what cash covers."""
    broker = _broker(tmp_path, clock, principal=1000.0)
    try:
        task = _pending_buy(broker, 100, 0.0, DAY)
        await asyncio.sleep(0)
        order = broker._active_orders[ASSET][0]
        assert order.extra  # the accepted order still carries its reservation record

        _quote(broker, 10.5, at=DAY, volume=1000)
        await asyncio.sleep(0)
        # 100 shares at 10.50 plus 5 commission is 1,055 > 1,000: no fill.
        assert broker.cash == pytest.approx(1000.0)
        assert db.trades_all(portfolio_id="paper").is_empty()

        await broker.cancel_order(order.qtoid)
        result = await task
        assert result.trades == []
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_fill_time_is_the_quote_instant_not_the_submission(tmp_path, clock):
    """A 10:05 quote fills a 10:00 order at 10:05 and persists that instant."""
    broker = _broker(tmp_path, clock)
    try:
        task = _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)
        quote_at = datetime.datetime(2024, 1, 2, 10, 5)
        clock.current = quote_at
        _quote(broker, 10.0, at=quote_at, volume=2)
        result = await task

        assert result.trades[0].tm == quote_at
        order = db.get_order(result.qt_oid)
        assert order.tm == DAY
        persisted = db.trades_all(portfolio_id="paper")
        assert persisted.row(0, named=True)["tm"] == quote_at
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_stale_quote_before_submission_cannot_execute(tmp_path, clock):
    """A quote stamped before the order existed must not book an earlier fill."""
    broker = _broker(tmp_path, clock)
    try:
        task = _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)
        stale = datetime.datetime(2024, 1, 2, 9, 59, 30)
        _quote(broker, 10.0, at=stale, volume=10)
        await asyncio.sleep(0)
        assert db.trades_all(portfolio_id="paper").is_empty()
        assert ASSET in broker._active_orders

        fresh = datetime.datetime(2024, 1, 2, 10, 0, 30)
        _quote(broker, 10.0, at=fresh, volume=11)
        result = await task
        assert result.trades[0].tm == fresh
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_each_partial_fill_records_its_own_quote_instant(tmp_path, clock):
    """A working order filled across two quotes keeps both execution instants."""
    broker = _broker(tmp_path, clock, principal=10_000.0)
    try:
        task = _pending_buy(broker, 200, 10.0, DAY)
        await asyncio.sleep(0)
        first = datetime.datetime(2024, 1, 2, 10, 5)
        second = datetime.datetime(2024, 1, 2, 10, 10)
        _quote(broker, 10.0, at=first, volume=1)
        await asyncio.sleep(0)
        _quote(broker, 10.0, at=second, volume=2)
        result = await task

        assert [trade.tm for trade in result.trades] == [first, second]
        persisted = db.trades_all(portfolio_id="paper").sort("tm")
        assert persisted["tm"].to_list() == [first, second]
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_quote_without_stamp_uses_the_broker_clock(tmp_path, clock):
    """An unstamped publisher quote still fills, timed by the simulated clock."""
    broker = _broker(tmp_path, clock)
    try:
        task = _pending_buy(broker, 100, 10.0, DAY)
        await asyncio.sleep(0)
        clock.current = datetime.datetime(2024, 1, 2, 10, 7)
        broker.on_quote({ASSET: {"lastPrice": 10.0, "volume": 2}})
        result = await task
        assert result.trades[0].tm == datetime.datetime(2024, 1, 2, 10, 7)
    finally:
        broker.close()
        db.close()


CHINA = datetime.timezone(datetime.timedelta(hours=8))


@pytest.mark.asyncio
async def test_aware_submission_rejects_a_quote_at_the_same_shanghai_instant(tmp_path, clock):
    """A UTC 02:00 stamp is Shanghai 10:00; a 10:00 order must not fill on an earlier one.

    The stale UTC 01:59:30 quote is Shanghai 09:59:30, before the 10:00
    submission.  Comparing tz-stripped strings would read 01:59 < 10:00 for
    one side and 09:59 < 10:00 for the other; only exchange-normalized
    comparison gets both right.
    """
    broker = _broker(tmp_path, clock)
    try:
        submitted = datetime.datetime(2024, 1, 2, 10, 0, tzinfo=CHINA)
        task = asyncio.create_task(
            broker.buy(ASSET, 100, price=10.0, order_time=submitted, timeout=5.0)
        )
        await asyncio.sleep(0)
        stale_utc = datetime.datetime(2024, 1, 2, 1, 59, 30, tzinfo=datetime.UTC)
        broker.on_quote(
            {
                ASSET: {
                    "lastPrice": 10.0,
                    "volume": 2,
                    "ts": stale_utc.isoformat(timespec="seconds"),
                }
            }
        )
        await asyncio.sleep(0)
        assert db.trades_all(portfolio_id="paper").is_empty()

        fresh_utc = datetime.datetime(2024, 1, 2, 2, 0, 30, tzinfo=datetime.UTC)
        broker.on_quote(
            {
                ASSET: {
                    "lastPrice": 10.0,
                    "volume": 3,
                    "ts": fresh_utc.isoformat(timespec="seconds"),
                }
            }
        )
        result = await task
        assert result.trades[0].tm == datetime.datetime(2024, 1, 2, 10, 0, 30)
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_aware_quote_allows_a_utc_submission_at_the_same_local_instant(tmp_path, clock):
    """A UTC 02:00 submission is Shanghai 10:00 and a Shanghai 10:00 quote fills it."""
    broker = _broker(tmp_path, clock)
    try:
        submitted = datetime.datetime(2024, 1, 2, 2, 0, tzinfo=datetime.UTC)
        task = asyncio.create_task(
            broker.buy(ASSET, 100, price=10.0, order_time=submitted, timeout=5.0)
        )
        await asyncio.sleep(0)
        broker.on_quote(
            {
                ASSET: {
                    "lastPrice": 10.0,
                    "volume": 2,
                    "ts": "2024-01-02T10:00:00+08:00",
                }
            }
        )
        result = await task
        assert result.trades[0].tm == datetime.datetime(2024, 1, 2, 10, 0)
    finally:
        broker.close()
        db.close()


@pytest.mark.asyncio
async def test_legacy_order_reservation_is_not_double_deducted_after_partial_fill(tmp_path, clock):
    """A pre-reservation order keys off remaining shares, so fills are not subtracted twice."""
    broker = _broker(tmp_path, clock, principal=3005.0)
    try:
        # A legacy order (no reserve_amount) for 300 shares at a 10.00 limit.
        order = Order(
            portfolio_id="paper",
            asset=ASSET,
            shares=300,
            side=OrderSide.BUY,
            bid_type=BidType.FIXED,
            price=10.0,
            tm=DAY,
            qtoid="legacy-1",
        )
        db.insert_order(order)
        with broker._lock:
            broker._active_orders[ASSET].append(order)

        _quote(broker, 10.0, at=DAY, volume=1)
        await asyncio.sleep(0)
        assert order.filled == 100
        # Remaining 200 shares at 10.00 plus one 5 fee still holds 2,005; a
        # single subtraction of the paid 1,005 would wrongly release it.
        from quantide.service.paper_support import order_reservation

        held = order_reservation(order, broker._order_trades[order.qtoid], broker._fee_for)
        assert held == pytest.approx(2005.0)
    finally:
        broker.close()
        db.close()
