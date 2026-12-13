"""Exchange-dated, provider-independent opening prints for queued paper orders."""

import datetime as dt
import math
from contextvars import ContextVar
from typing import Any

from quantide.core.domain.events import QuoteSnapshot
from quantide.service.paper_support import exchange_naive

AUCTION_END = dt.time(9, 25)
SESSION_END = dt.time(15)
opening_print: ContextVar[QuoteSnapshot | None] = ContextVar("opening_print", default=None)


def intent_asset(row: dict[str, Any]) -> str:
    args = row.get("args")
    return str(args[0] if args else (row.get("kwargs") or {}).get("asset", ""))


def confirmed_open(snapshot: QuoteSnapshot | None, now: dt.datetime) -> QuoteSnapshot | None:
    """Never infer a trade date, auction price or positive volume from receipt time."""
    if snapshot is None or not snapshot.price or not math.isfinite(snapshot.price):
        return None
    if snapshot.price <= 0 or not snapshot.open or not math.isfinite(snapshot.open):
        return None
    stamp = exchange_naive(snapshot.ts)
    if stamp is None or stamp.date() != now.date() or stamp > now:
        return None
    if stamp.time() < AUCTION_END or snapshot.open <= 0:
        return None
    if snapshot.volume is None or not math.isfinite(snapshot.volume) or snapshot.volume <= 0:
        return None
    return snapshot


def opening_quote(asset: str) -> dict[str, Any] | None:
    """Scope sizing, price checks and immediate matching to just this submission."""
    snap = opening_print.get()
    if snap is None or snap.symbol != asset:
        return None
    return {"lastPrice": snap.open, "open": snap.open, "volume": snap.volume, "ts": snap.ts}
