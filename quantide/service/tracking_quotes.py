"""Realtime mark-to-market helpers for shadow tracking."""

from __future__ import annotations

import datetime
from typing import Any, cast


def update_shadow_quotes(
    store: Any,
    runtime_id: str,
    quotes: dict[str, Any],
    *,
    quote_at: datetime.datetime | str | None = None,
) -> dict[str, Any] | None:
    """Mark the current shadow holdings to the latest trusted quote batch."""
    state = cast(dict[str, Any] | None, store.get_shadow_state(runtime_id))
    if state is None:
        return None
    positions = list(state.get("positions") or [])
    if not _update_positions(positions, quotes):
        return state
    market_value = sum(float(item.get("mv") or 0) for item in positions)
    nav = float(state.get("cash") or 0) + market_value
    stamp = (
        quote_at.isoformat(timespec="seconds")
        if isinstance(quote_at, datetime.datetime)
        else str(quote_at or "")
    )
    store.save_shadow_state(
        runtime_id,
        str(state.get("portfolio_id") or ""),
        cash=float(state.get("cash") or 0),
        positions=positions,
        last_bar_slot=str(state.get("last_bar_slot") or ""),
        market_value=market_value,
        nav=nav,
        last_quote_at=stamp,
    )
    state.update(market_value=market_value, nav=nav, last_quote_at=stamp, positions=positions)
    return state


def _update_positions(positions: list[dict[str, Any]], quotes: dict[str, Any]) -> bool:
    changed = False
    for position in positions:
        raw = quotes.get(str(position.get("asset") or ""))
        value = raw.get("price", raw.get("lastPrice")) if isinstance(raw, dict) else None
        try:
            price = float(value or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        position["mv"] = float(position.get("shares") or 0) * price
        changed = True
    return changed
