"""Fill-price rules shared by the day and minute backtest matchers.

Slippage is a modelling cost applied on top of the matched price.  It must never
push a limit order through its own limit, and it must never print a price beyond
the daily limit.  Keeping these rules in one module lets both matchers use the
same order of operations instead of each re-implementing a slightly different
one.
"""

from __future__ import annotations

import datetime
from typing import Any

from quantide.core.enums import BidType, OrderSide
from quantide.core.errors import LimitPrice, TradingHaltedError
from quantide.data.models import Order


def ensure_bar_tradable(asset: str, row: dict[str, Any]) -> None:
    """Reject explicitly suspended bars (`volume <= 0`, `price_status`, or null close)."""
    status = str(row.get("price_status") or "").strip().lower()
    if status == "suspended":
        raise TradingHaltedError(asset)
    if "volume" in row and row["volume"] is not None and float(row["volume"]) <= 0:
        raise TradingHaltedError(asset)
    if row.get("close") is None:
        raise TradingHaltedError(asset)


def clamp_fill_to_limit(order: Order, price: float, side: OrderSide) -> float:
    """Keep a limit order from filling worse than its own limit price.

    Market orders (``BidType.MARKET``) keep the slipped price because their
    ``order.price`` is only a protective bound.
    """
    if order.bid_type is not BidType.FIXED or order.price <= 0:
        return price
    if side == OrderSide.BUY:
        return min(price, float(order.price))
    return max(price, float(order.price))


def day_fill_prices(
    broker: Any, order: Order, row: dict[str, Any], side: OrderSide, limit: float
) -> tuple[float, float]:
    """Resolve the day-level reference/fill price and enforce price limits."""
    is_buy = side == OrderSide.BUY
    base_price = row["open"] if order.tm.time() <= datetime.time(9, 30) else row["close"]
    match_price = broker._apply_slippage(base_price, side)
    label = "涨" if is_buy else "跌"
    if limit <= 0:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 在 {row['date']} 缺少{label}停价数据，拒绝成交",
            dt=order.tm,
        )
        raise LimitPrice(order.asset, base_price)
    if (is_buy and base_price >= limit) or (not is_buy and base_price <= limit):
        broker._log(
            "WARNING",
            f"资产 {order.asset} 在 {row['date']} 处于{label}停，无法成交",
            dt=order.tm,
        )
        raise LimitPrice(order.asset, base_price)
    if (is_buy and match_price >= limit) or (not is_buy and match_price <= limit):
        broker._log(
            "WARNING",
            (f"资产 {order.asset} 滑点后价格 {match_price} 超过{label}停价 {limit}，无法成交"),
            dt=order.tm,
        )
        raise LimitPrice(order.asset, match_price)
    return base_price, match_price


def minute_fill_price(
    broker: Any,
    order: Order,
    mean_price: float,
    side: OrderSide,
    up_limit: float,
    down_limit: float,
) -> float:
    """Apply slippage on the minute path and enforce limits in that order.

    The day path rejects a slipped price that crossed the daily limit; the
    minute path must do the same instead of silently filling through the limit
    and then clamping to the order price.
    """
    slipped = broker._apply_slippage(mean_price, side)
    # Filling *at* the limit is legitimate (the bar traded there); a slipped
    # price strictly beyond the limit is not a printable price at all.
    if side == OrderSide.BUY and up_limit > 0 and slipped > up_limit:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 滑点后价格 {slipped} 超过涨停价 {up_limit}，无法成交",
            dt=order.tm,
        )
        raise LimitPrice(order.asset, slipped)
    if side == OrderSide.SELL and down_limit > 0 and slipped < down_limit:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 滑点后价格 {slipped} 低于跌停价 {down_limit}，无法成交",
            dt=order.tm,
        )
        raise LimitPrice(order.asset, slipped)
    return clamp_fill_to_limit(order, slipped, side)
