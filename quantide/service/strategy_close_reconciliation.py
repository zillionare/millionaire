"""Canonical end-of-day valuation for paper and shadow tracking rows.

The paper matcher may see an opening tick before the final daily bar is
published.  Once the raw daily bar is available, tracking values are repaired
from that canonical bar while the original trades remain unchanged for audit.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import datetime

    from quantide.service.runtime_models import StrategyRuntime
    from quantide.service.strategy_tracking import TrackingStore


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
        if not isinstance(shares_value, (int, float)):
            continue
        if (
            not isinstance(close_value, (int, float))
            or not math.isfinite(close_value)
            or close_value <= 0
        ):
            # Missing close is not a zero valuation. Keep the last marked value.
            total += float(position.get("mv") or 0)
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


def reconcile_close_rows(
    store: TrackingStore,
    runtime: StrategyRuntime,
    day: datetime.date,
    rows: tuple[dict[str, Any], ...],
    bars: dict[str, dict[str, Any]],
    fill_field: str,
) -> tuple[list[dict[str, Any]], float] | None:
    """Revalue from the original cash. Persist the basis and valuation together."""
    changed = False
    details: list[dict[str, Any]] = []
    corrected_nav: list[float] = []
    for row in rows:
        raw_cash = row.get("raw_cash")
        basis = row if raw_cash is None else dict(row, cash=raw_cash)
        corrected, row_details, _ = canonicalize_row(
            basis, bars, row.get("trades"), fill_field=fill_field
        )
        corrected_nav.append(float(corrected["nav"]))
        if raw_cash is not None and all(
            row[key] == corrected[key] for key in ("cash", "nav", "market_value")
        ):
            continue
        changed = True
        details.extend(row_details)
        store.save_daily(
            raw_cash=float(basis["cash"]),
            runtime_id=runtime.runtime_id,
            portfolio_id=runtime.portfolio_id,
            day=day,
            source=str(corrected["source"]),
            nav=float(corrected["nav"]),
            cash=float(corrected["cash"]),
            market_value=float(corrected["market_value"]),
            positions=list(corrected.get("positions") or []),
            trades=list(corrected.get("trades") or []),
            model_hash=str(corrected.get("model_hash") or ""),
            bar_interval=str(corrected.get("bar_interval") or "1d"),
        )
    if not changed:
        return None
    return details, abs(corrected_nav[0] - corrected_nav[1]) if len(corrected_nav) == 2 else 0.0


__all__ = ["canonical_bars", "canonicalize_row", "reconcile_close_rows"]
