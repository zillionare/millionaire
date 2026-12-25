"""Shared paper-account rules: cash reservation and quote execution instants.

Two facts must survive independently for a working paper order:

* the cash it may consume, held back from every other working buy order until
  it fills or is cancelled; and
* the instant a market snapshot represents, which is the fill instant and may
  be later than the order's submission instant.

Neither rule belongs to the matcher alone or to order entry alone, so both live
here instead of being duplicated in ``paper_orders`` and ``paper_matching``.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from quantide.data.models import Order, Trade


def exchange_naive(value: Any) -> datetime.datetime | None:
    """Return a naive exchange-local instant, or ``None`` for a non-instant value."""
    from quantide.config.settings import DEFAULT_TIMEZONE

    if isinstance(value, datetime.datetime):
        moment: datetime.datetime = value
        if moment.tzinfo is not None:
            moment = moment.astimezone(DEFAULT_TIMEZONE)
        return moment.replace(tzinfo=None)
    if isinstance(value, datetime.date):
        return datetime.datetime.combine(value, datetime.time.min)
    return None


def _parse_text(value: str) -> datetime.datetime | None:
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return exchange_naive(parsed)


def _epoch_moment(value: float) -> datetime.datetime | None:
    """Interpret epoch seconds or milliseconds as an exchange-local instant."""
    from quantide.config.settings import DEFAULT_TIMEZONE

    seconds = value / 1000.0 if abs(value) >= 1e11 else value
    try:
        return datetime.datetime.fromtimestamp(seconds, tz=DEFAULT_TIMEZONE).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def quote_moment(quote: Mapping[str, Any]) -> datetime.datetime | None:
    """Return the instant a market snapshot represents, if the publisher stamped it.

    Publishers use ``ts``; the hub's compatibility view uses ``time`` in epoch
    milliseconds.  An unstamped quote returns ``None`` so the caller can use
    its simulated/exchange clock rather than inventing an execution instant.
    """
    for key in ("ts", "time", "quote_ts"):
        value = quote.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, str):
            parsed = _parse_text(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = _epoch_moment(float(value))
        else:
            parsed = exchange_naive(value)
        if parsed is not None:
            return parsed
    return None


def order_extra(order: Order) -> dict[str, Any]:
    """Return the decoded ``Order.extra`` payload, or an empty mapping."""
    extra = getattr(order, "extra", "") or ""
    if not extra:
        return {}
    try:
        payload = json.loads(extra)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _recorded_reserve(order: Order) -> float | None:
    """Return the durable whole-order reserve recorded at acceptance, if any."""
    try:
        reserved = float(order_extra(order).get("reserve_amount") or 0.0)
    except (TypeError, ValueError):
        return None
    return reserved if reserved > 0 else None


def affordable_lot(budget: float, price: float, fee: Callable[[float], float]) -> int:
    """Largest whole lot covering both notional and fees, including minimum commission."""
    low, high = 0, int(budget / price / 100)
    while low < high:
        mid = (low + high + 1) // 2
        amount = mid * 100 * price
        if amount + fee(amount) <= budget:
            low = mid
        else:
            high = mid - 1
    return low * 100


def reservation_amount(order: Order, fee: Callable[[float], float]) -> float:
    """Return the cash this buy order reserves, measured on the remaining shares.

    A durable ``reserve_amount`` is the whole-order figure written when the
    order was accepted.  Orders written before reservations existed have no
    such record, so their remaining fixed-limit basis (the worst legal fill
    price) stands in for it.
    """
    recorded = _recorded_reserve(order)
    if recorded is not None:
        return recorded
    price = float(getattr(order, "price", 0) or 0)
    remaining = max(float(order.shares) - float(order.filled), 0.0)
    if price <= 0 or remaining <= 0:
        return 0.0
    basis = price * remaining
    return basis + fee(basis)


def spent_on_order(trades: Iterable[Trade]) -> float:
    """Cash already paid for one order's fills, including their fees."""
    return sum(float(t.amount) + float(t.fee) for t in trades)


def order_reservation(
    order: Order, trades: Iterable[Trade], fee: Callable[[float], float]
) -> float:
    """Cash still held for one buy order after the fills booked so far.

    A recorded whole-order reserve shrinks by the cash already spent and never
    goes below zero, so a fill that cost more than its share cannot make the
    account release cash it never had.  A legacy order has no recorded reserve
    and its fallback is already computed on the *remaining* shares, so its
    fills must not be subtracted a second time.
    """
    recorded = _recorded_reserve(order)
    if recorded is None:
        return reservation_amount(order, fee)
    return max(recorded - spent_on_order(trades), 0.0)


def reserved_cash(
    active_orders: Mapping[str, list[Order]],
    order_trades: Mapping[str, list[Trade]],
    fee: Callable[[float], float],
) -> float:
    """Total cash held across every working buy order."""
    from quantide.core.enums import OrderSide

    total = 0.0
    for orders in active_orders.values():
        for order in orders:
            if order.side != OrderSide.BUY:
                continue
            total += order_reservation(order, order_trades.get(order.qtoid, []), fee)
    return total


__all__ = [
    "exchange_naive",
    "order_extra",
    "order_reservation",
    "quote_moment",
    "reservation_amount",
    "reserved_cash",
    "spent_on_order",
]
