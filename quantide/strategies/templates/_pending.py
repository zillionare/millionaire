"""Shared helper: is an order already queued for this asset?"""

from __future__ import annotations

from typing import Any


def has_pending_order(broker: Any, asset: str) -> bool:
    """Return whether the next-open queue already holds an order for ``asset``."""
    for entry in getattr(broker, "pending", None) or ():
        try:
            _method, args, kwargs = entry
        except (TypeError, ValueError):
            continue
        if (args and str(args[0]) == asset) or kwargs.get("asset") == asset:
            return True
    return False
