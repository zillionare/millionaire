"""Canonical end-of-day valuation for paper and shadow tracking rows.

The paper matcher may see an opening tick before the final daily bar is
published.  Once the raw daily bar is available, tracking values are repaired
from that canonical bar while the original trades remain unchanged for audit.
"""

from __future__ import annotations

from typing import Any


def _side_sign(value: Any) -> int:
    text = str(getattr(value, "name", value)).upper()
    return -1 if value == -1 or "SELL" in text or "卖" in text else 1


def _trade_rows(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dicts"):
        return [dict(row) for row in value.to_dicts()]
    return [dict(row) for row in value if isinstance(row, dict)]


def _trade_adjustment(
    trades: Any, bars: dict[str, dict[str, Any]], fill_field: str
) -> tuple[list[dict[str, Any]], float]:
    details: list[dict[str, Any]] = []
    cash_delta = 0.0
    for trade in _trade_rows(trades):
        asset = str(trade.get("asset") or "")
        bar = bars.get(asset) or {}
        raw_value = trade.get("price")
        canonical_value = bar.get(fill_field)
        shares_value = trade.get("shares")
        if not isinstance(raw_value, (int, float)):
            continue
        if not isinstance(canonical_value, (int, float)):
            continue
        if not isinstance(shares_value, (int, float)):
            continue
        raw = float(raw_value)
        canonical = float(canonical_value)
        shares = float(shares_value)
        if raw <= 0 or canonical <= 0 or shares <= 0:
            continue
        difference = raw - canonical
        if abs(difference) <= 1e-9:
            continue
        cash_delta += _side_sign(trade.get("side")) * shares * difference
        details.append(
            {
                "asset": asset,
                "stored_price": raw,
                "canonical_price": canonical,
                "shares": shares,
                "difference": difference,
            }
        )
    return details, cash_delta


def _market_value(positions: Any, bars: dict[str, dict[str, Any]]) -> float:
    total = 0.0
    for position in positions or []:
        asset = str(position.get("asset") or "")
        shares_value = position.get("shares") or 0
        close_value = (bars.get(asset) or {}).get("close")
        if not isinstance(shares_value, (int, float)) or not isinstance(close_value, (int, float)):
            continue
        shares = float(shares_value)
        close = float(close_value)
        if shares > 0 and close > 0:
            total += shares * close
    return total


def canonicalize_row(
    row: dict[str, Any],
    bars: dict[str, dict[str, Any]],
    trades: Any = (),
    *,
    fill_field: str = "open",
) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
    """Revalue one daily tracking row using raw daily bars.

    ``cash`` is adjusted only for the difference between the stored fill and
    the canonical fill.  The position and trade ledger stays intact.  The
    returned details are safe to render in a user-facing risk event.
    """
    details, cash_delta = _trade_adjustment(trades, bars, fill_field)
    market_value = _market_value(row.get("positions"), bars)
    corrected = dict(row)
    corrected["cash"] = float(row.get("cash") or 0) + cash_delta
    corrected["market_value"] = market_value
    corrected["nav"] = corrected["cash"] + market_value
    return corrected, details, cash_delta


def canonical_bars(frame: Any) -> dict[str, dict[str, Any]]:
    if frame is None:
        return {}
    rows = frame.to_dicts() if hasattr(frame, "to_dicts") else frame
    return {str(row["asset"]): dict(row) for row in rows if row.get("asset")}


__all__ = ["canonical_bars", "canonicalize_row"]
