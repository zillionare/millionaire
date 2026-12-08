"""Shared paper helpers: reservation arithmetic and quote-instant decoding."""

import datetime
import json

import pytest

from quantide.core.enums import BidType, OrderSide
from quantide.data.models import Order, Trade
from quantide.service import paper_support


def _fee(amount: float) -> float:
    return max(5.0, amount * 1e-4)


def _order(**overrides) -> Order:
    values = {
        "portfolio_id": "p",
        "asset": "000001.SZ",
        "shares": 200,
        "price": 10.0,
        "side": OrderSide.BUY,
        "bid_type": BidType.FIXED,
        "tm": datetime.datetime(2024, 1, 2, 10, 0),
        "qtoid": "q1",
    }
    values.update(overrides)
    return Order(**values)


def _trade(shares: float, price: float, fee: float) -> Trade:
    return Trade(
        portfolio_id="p",
        tid=f"t{shares}",
        qtoid="q1",
        foid="",
        asset="000001.SZ",
        shares=shares,
        price=price,
        amount=shares * price,
        tm=datetime.datetime(2024, 1, 2, 10, 5),
        side=OrderSide.BUY,
        cid="",
        fee=fee,
    )


def test_quote_moment_reads_iso_and_epoch_millis():
    assert paper_support.quote_moment({"ts": "2024-01-02T10:05:00"}) == datetime.datetime(
        2024, 1, 2, 10, 5
    )
    millis = int(datetime.datetime(2024, 1, 2, 10, 5, tzinfo=datetime.UTC).timestamp() * 1000)
    moment = paper_support.quote_moment({"time": millis})
    assert moment is not None and moment.utcoffset() is None


def test_quote_moment_without_a_stamp_is_none():
    assert paper_support.quote_moment({"lastPrice": 10.0}) is None
    assert paper_support.quote_moment({"ts": "not-a-time"}) is None
    assert paper_support.quote_moment({"ts": ""}) is None


def test_exchange_naive_handles_dates_and_aware_instants():
    aware = datetime.datetime(2024, 1, 2, 2, 5, tzinfo=datetime.UTC)
    assert paper_support.exchange_naive(aware).utcoffset() is None
    assert paper_support.exchange_naive(datetime.date(2024, 1, 2)) == datetime.datetime(
        2024, 1, 2
    )
    assert paper_support.exchange_naive("x") is None


def test_reservation_amount_prefers_durable_extra():
    order = _order(extra=json.dumps({"reserve_amount": 1005.0}))
    assert paper_support.reservation_amount(order, _fee) == 1005.0


def test_reservation_amount_falls_back_to_fixed_limit_basis():
    order = _order(extra="", filled=100)
    assert paper_support.reservation_amount(order, _fee) == pytest.approx(1005.0)


def test_reservation_amount_without_price_is_zero():
    assert paper_support.reservation_amount(_order(price=0.0, extra=""), _fee) == 0.0


def test_order_reservation_shrinks_by_spent_cash_and_stays_non_negative():
    order = _order(extra=json.dumps({"reserve_amount": 1005.0}))
    filled = [_trade(100, 10.0, 5.0)]
    assert paper_support.order_reservation(order, filled, _fee) == pytest.approx(0.0)
    over = [_trade(100, 10.0, 50.0)]
    assert paper_support.order_reservation(order, over, _fee) == 0.0


def test_legacy_order_reservation_uses_remaining_without_double_subtracting():
    """No recorded reserve: remaining basis already nets prior fills, so ignore them."""
    order = _order(extra="", shares=300, filled=100)
    filled = [_trade(100, 10.0, 5.0)]
    # 200 remaining × 10.00 + 5 fee = 2,005; subtracting the paid 1,005 would
    # wrongly release cash the order still needs.
    assert paper_support.order_reservation(order, filled, _fee) == pytest.approx(2005.0)
    assert paper_support.order_reservation(order, [], _fee) == pytest.approx(2005.0)


def test_reserved_cash_counts_only_working_buys():
    first = _order(extra=json.dumps({"reserve_amount": 1005.0}))
    sell = _order(qtoid="q2", side=OrderSide.SELL, extra="")
    done = _order(qtoid="q3", extra=json.dumps({"reserve_amount": 1005.0}))
    active = {"A": [first, sell, done]}
    trades = {"q3": [_trade(200, 10.0, 5.0)]}
    assert paper_support.reserved_cash(active, trades, _fee) == pytest.approx(1005.0)
