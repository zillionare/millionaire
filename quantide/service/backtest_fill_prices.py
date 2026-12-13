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

from quantide.core.enums import OrderSide
from quantide.core.errors import LimitPrice, MarketLimitRejection, TradingHaltedError
from quantide.data.models import Order
from quantide.service.fill_pricing import clamp_fill_to_limit

__all__ = [
    "clamp_fill_to_limit",
    "day_fill_prices",
    "ensure_bar_tradable",
    "minute_fill_price",
    "select_match_bars",
]


def ensure_bar_tradable(asset: str, row: dict[str, Any]) -> None:
    """Reject explicitly suspended bars (`volume <= 0`, `price_status`, or null close)."""
    status = str(row.get("price_status") or "").strip().lower()
    if status == "suspended":
        raise TradingHaltedError(asset)
    if "volume" in row and row["volume"] is not None and float(row["volume"]) <= 0:
        raise TradingHaltedError(asset)
    if row.get("close") is None:
        raise TradingHaltedError(asset)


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
        raise MarketLimitRejection(order.asset, base_price)
    if (is_buy and match_price > limit) or (not is_buy and match_price < limit):
        broker._log(
            "WARNING",
            (f"资产 {order.asset} 滑点后价格 {match_price} 超过{label}停价 {limit}，无法成交"),
            dt=order.tm,
        )
        raise MarketLimitRejection(order.asset, match_price)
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
    # The matching reference represents the visible bar price.  Board
    # eligibility is decided from it before modeled slippage is applied.
    if side == OrderSide.BUY and up_limit > 0 and mean_price >= up_limit:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 当前撮合参考价 {mean_price} 已到涨停价 {up_limit}，无法成交",
            dt=order.tm,
        )
        raise MarketLimitRejection(order.asset, mean_price)
    if side == OrderSide.SELL and down_limit > 0 and mean_price <= down_limit:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 当前撮合参考价 {mean_price} 已到跌停价 {down_limit}，无法成交",
            dt=order.tm,
        )
        raise MarketLimitRejection(order.asset, mean_price)

    slipped = broker._apply_slippage(mean_price, side)
    # A slipped price may equal the band when the visible market reference was
    # inside it; only a strict post-slippage cross is an invalid fill.
    if side == OrderSide.BUY and up_limit > 0 and slipped > up_limit:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 滑点后价格 {slipped} 超过涨停价 {up_limit}，无法成交",
            dt=order.tm,
        )
        raise MarketLimitRejection(order.asset, slipped)
    if side == OrderSide.SELL and down_limit > 0 and slipped < down_limit:
        broker._log(
            "WARNING",
            f"资产 {order.asset} 滑点后价格 {slipped} 低于跌停价 {down_limit}，无法成交",
            dt=order.tm,
        )
        raise MarketLimitRejection(order.asset, slipped)
    return clamp_fill_to_limit(order, slipped, side)


def missing_daily_quote(broker: Any, asset: str, day: datetime.date) -> bool:
    """Distinguish an absent security from a missing session or invalid price band."""
    import polars as pl

    read = getattr(broker._data_feed, "get_bars_in_range", None)
    if not callable(read) or not asset:
        return False
    bars = read(day, day, assets=None, adjust=None, eager_mode=True)
    if bars is None or bars.is_empty() or not {"date", "asset", "open"} <= set(bars.columns):
        return False
    session = bars.filter(pl.col("date").cast(pl.Date) == day)
    return not session["asset"].is_in([asset]).any() and bool(
        (session["open"].is_finite() & (session["open"] > 0)).any()
    )


def select_match_bars(
    broker: Any,
    asset: str,
    order_time: datetime.datetime,
    kwargs: dict[str, Any],
) -> Any:
    """Read the matching bars, separating the fill instant from the price bucket.

    A queued next-open order is executable at ``order_time`` but its price comes
    from the bucket whose closing label is ``match_time``; only that separated
    path records ``order_time`` as the trade instant.  A normal closed-bar fill
    keeps the matched bucket label on the trade.
    """
    match_time = kwargs.get("match_time")
    match_time = match_time if isinstance(match_time, datetime.datetime) else None
    return broker._price_for_match(
        asset,
        order_time,
        str(kwargs.get("fill_timing", "")).lower(),
        match_time=match_time,
        trade_time=order_time if match_time is not None else None,
    )
