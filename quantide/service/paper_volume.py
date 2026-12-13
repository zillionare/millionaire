"""Single-use cumulative quote capacity within one paper account."""

import datetime as dt
import json
import math
from dataclasses import dataclass
from typing import Any

from quantide.data.models import Order
from quantide.service.paper_support import order_extra, quote_moment


@dataclass
class VolumeWindow:
    """The most recent dated print and the unallocated shares in its delta."""

    stamp: dt.datetime = dt.datetime.min
    cumulative: int = 0
    available: int = 0

    def capacity(self, quote: dict[str, Any], *, opening: bool = False) -> float:
        value = quote.get("volume")
        if value is None:
            return float("inf") if "volume" not in quote else 0
        if not math.isfinite(float(value)) or float(value) < 0:
            return 0
        total = round(float(value) * 100)
        stamp = quote_moment(quote)
        if stamp is None:  # Legacy undated replay ticks carry incremental lots.
            return total
        if stamp < self.stamp:
            return 0
        prior = self.cumulative if stamp.date() == self.stamp.date() else 0
        if total < prior:
            return 0
        if stamp == self.stamp and total == prior:
            return self.available if opening else 0
        self.stamp, self.cumulative, self.available = stamp, total, total - prior
        return self.available

    def allocate(self, order: Order, quote: dict[str, Any], shares: float) -> None:
        """Persist the watermark with the order in the existing atomic fill transaction."""
        if quote.get("volume") is None or quote_moment(quote) != self.stamp:
            return
        self.available -= int(shares)
        extra = order_extra(order)
        extra["quote_volume"] = [self.stamp.isoformat(), self.cumulative, self.available]
        order.extra = json.dumps(extra)

    def restore(self, order: Order) -> None:
        marker = order_extra(order).get("quote_volume")
        if not marker:
            return
        stamp, total, remaining = dt.datetime.fromisoformat(marker[0]), marker[1], marker[2]
        if (stamp, total, -remaining) > (self.stamp, self.cumulative, -self.available):
            self.stamp, self.cumulative, self.available = stamp, total, remaining
