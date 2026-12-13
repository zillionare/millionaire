"""Normalize actual and shadow rows before binding the tracking ledger."""

from typing import Any


def bar_fields(bar: dict[str, Any]) -> dict[str, Any]:
    return dict(
        source=str(bar["source"]),
        nav=float(bar.get("nav") or 0),
        cash=float(bar.get("cash") or 0),
        market_value=float(bar.get("market_value") or 0),
        positions=list(bar.get("positions") or []),
        trades=list(bar.get("trades") or []),
        model_hash=str(bar.get("model_hash") or ""),
        model_ref=str(bar.get("model_ref") or ""),
    )
