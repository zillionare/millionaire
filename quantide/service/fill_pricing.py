"""Shared fill-price rules for backtest and paper matching.

A-share cash equities quote in 0.01 yuan ticks, so a slipped price must land on
that grid.  The direction follows the exchange convention: a buy may only pay
up (round up), a sell may only receive down (round down).  The arithmetic runs
on ``Decimal(str(...))`` values taken from the raw inputs, so a price that is
already exactly on the tick is never pushed one tick further by binary float
noise such as ``10.0 * 1.001``, which evaluates just below ``10.01``.

A slipped fill must also respect the order's own limit: a fixed buy may not
print above its limit and a fixed sell may not print below it, even when tick
rounding pushes the slipped price past it.  Both matchers call these functions;
neither keeps its own multiply-and-round or its own clamp.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

from quantide.core.enums import BidType, OrderSide
from quantide.data.models import Order

#: Minimum price increment for A-share cash equities (yuan).
PRICE_TICK = Decimal("0.01")


def slipped_fill_price(price: float, side: OrderSide, slippage: float) -> float:
    """Return ``price`` moved by ``slippage`` and rounded onto the price tick.

    A zero or negative slippage leaves the reference price untouched, preserving
    the established "no slippage, no adjustment" behaviour.  A buy rounds up and
    a sell rounds down, so slippage never improves the fill for the trader.
    """
    if price <= 0 or slippage <= 0:
        return price
    rate = Decimal(str(slippage))
    factor = Decimal(1) + rate if side == OrderSide.BUY else Decimal(1) - rate
    if factor <= 0:
        # A 100%-or-worse sell slippage has no legal price; let the caller's
        # limit/price checks reject it instead of inventing one here.
        return price
    rounding = ROUND_CEILING if side == OrderSide.BUY else ROUND_FLOOR
    with localcontext() as ctx:
        ctx.prec = 34
        exact = Decimal(str(price)) * factor
        return float(exact.quantize(PRICE_TICK, rounding=rounding))


def clamp_fill_to_limit(order: Order, price: float, side: OrderSide) -> float:
    """Keep a fixed-limit fill from printing worse than the order's own limit.

    A buy may not pay above its limit and a sell may not receive below it, even
    when tick rounding pushes the slipped price past the bound.  Market orders
    (``BidType.MARKET``) keep the slipped price because their ``order.price`` is
    only a protective reference, not a cap.  Both matchers call this one rule.
    """
    if order.bid_type is not BidType.FIXED or order.price <= 0:
        return price
    if side == OrderSide.BUY:
        return min(price, float(order.price))
    return max(price, float(order.price))
