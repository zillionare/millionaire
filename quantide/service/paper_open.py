"""Exchange-dated, provider-independent opening prints for queued paper orders."""

import datetime as dt
import math
from contextvars import ContextVar
from itertools import groupby
from typing import Any

from quantide.core.domain.events import QuoteSnapshot
from quantide.service.paper_support import exchange_naive

AUCTION_END = dt.time(9, 25)
# The 09:25 call auction quote is not the executable opening print.  A
# next-open order may only be matched after continuous trading starts and a
# quote carrying the same day's opening price has arrived.
OPEN_CONFIRMATION = dt.time(9, 30)
SESSION_END = dt.time(15)


def wait_for_prior_order(row: dict[str, Any], current: dt.datetime) -> bool:
    """Preserve daily order priority until the last scheduled opening retry."""
    return (
        not row.get("target_bar")
        and row["target_date"] == current.date().isoformat()
        and current.time() < dt.time(9, 34)
    )


opening_print: ContextVar[QuoteSnapshot | None] = ContextVar("opening_print", default=None)


def intent_asset(row: dict[str, Any]) -> str:
    args = row.get("args")
    return str(args[0] if args else (row.get("kwargs") or {}).get("asset", ""))


def daily_execution_order(runtime: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize unordered LightGBM exits, including queues saved before upgrade.

    The two accounts can enumerate the same positions in different orders.
    Only the sell block is unordered. Keep ranked purchases and every other
    strategy's submission order intact.
    """
    if getattr(runtime, "mode", None) != "paper" or (
        getattr(runtime, "strategy_name", None) != "LightGBM1DStrategy"
    ):
        return rows
    ordered = []
    for (_, _, method), orders in groupby(
        rows, key=lambda row: (row["target_date"], row["signal_date"], row["method"])
    ):
        block = list(orders)
        if method in {"sell", "sell_percent"}:
            block.sort(key=intent_asset)
        ordered.extend(block)
    return ordered


def confirmed_open(
    snapshot: QuoteSnapshot | None,
    now: dt.datetime,
    *,
    require_continuous_open: bool = False,
) -> QuoteSnapshot | None:
    """Validate a dated opening snapshot.

    ``require_continuous_open`` is used by executable paper orders.  The
    default keeps the lower-level quote observer compatible with auction
    diagnostics, while order matching never accepts the 09:25 auction print.
    """
    if snapshot is None or not snapshot.price or not math.isfinite(snapshot.price):
        return None
    if snapshot.price <= 0 or not snapshot.open or not math.isfinite(snapshot.open):
        return None
    stamp = exchange_naive(snapshot.ts)
    if stamp is None or stamp.date() != now.date() or stamp > now:
        return None
    earliest = OPEN_CONFIRMATION if require_continuous_open else AUCTION_END
    if stamp.time() < earliest or snapshot.open <= 0:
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
