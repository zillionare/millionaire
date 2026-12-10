"""T+1-realizable 30-minute labels and the execution-time availability check.

The label for a signal bar is the return from the next bar's open to the first
30-minute bar open of the trading day after entry.  Both ends are opens the
strategy could actually have traded, and the exit is the earliest bar at which
T+1 makes the position sellable.

The same module answers "may this sell intent trade at its fill time?", which is
the rule the strategy wind tunnel's S4 check enforces.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Literal

import polars as pl

SLOTS_PER_DAY = 8
FIRST_SLOT = dt.time(10, 0)
LAST_SLOT = dt.time(15, 0)


@dataclass(frozen=True)
class ReturnLabelSpec:
    """A per-asset forward return label (30m and 1d)."""

    entry: Literal["next_bar_open", "next_day_first_bar_open"] = "next_bar_open"
    exit: Literal["next_trading_day_first_bar_open"] = "next_trading_day_first_bar_open"

    @property
    def formula(self) -> str:
        return "exit_open / entry_open - 1"

    def as_dict(self) -> dict[str, str]:
        return {"kind": "return", "entry": self.entry, "exit": self.exit}


DEFAULT_MINUTE_LABEL = ReturnLabelSpec()


def _as_datetime(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value
    raise TypeError(f"30m label expects a datetime bar timestamp, got {type(value)!r}")


def _bar_index(frame: pl.DataFrame) -> dict[str, list[dict[str, Any]]]:
    """Group bars by asset in (date, asset) order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in frame.sort(["asset", "date"]).iter_rows(named=True):
        grouped.setdefault(str(row["asset"]), []).append(row)
    return grouped


def _first_bar_of_day(bars: list[dict[str, Any]]) -> dict[dt.date, dict[str, Any]]:
    first: dict[dt.date, dict[str, Any]] = {}
    for bar in bars:
        day = _as_datetime(bar["date"]).date()
        first.setdefault(day, bar)
    return first


def _signal_rows(
    asset: str,
    asset_bars: list[dict[str, Any]],
    day_first: dict[dt.date, dict[str, Any]],
    days: list[dt.date],
) -> list[dict[str, Any]]:
    """One label row per signal bar; the final bar has no next bar to enter on."""
    day_position = {day: index for index, day in enumerate(days)}
    rows: list[dict[str, Any]] = []
    for index, bar in enumerate(asset_bars[:-1]):
        entry_bar = asset_bars[index + 1]
        exit_index = day_position[_as_datetime(entry_bar["date"]).date()] + 1
        exit_bar = day_first[days[exit_index]] if exit_index < len(days) else None
        rows.append(
            {
                "date": bar["date"],
                "asset": asset,
                "signal_day": _as_datetime(bar["date"]).date(),
                "entry_date": entry_bar["date"],
                "exit_date": exit_bar["date"] if exit_bar is not None else None,
                "label": _forward_return(entry_bar, exit_bar),
            }
        )
    return rows


def compute_minute_labels(
    bars: pl.DataFrame,
    *,
    spec: ReturnLabelSpec = DEFAULT_MINUTE_LABEL,
) -> pl.DataFrame:
    """Add ``label`` to every signal bar, or ``null`` when the exit is missing.

    ``bars`` must be closed 30-minute bars with ``date`` (bar close time),
    ``asset`` and ``open``.  A forming bar must never be passed in.
    """
    del spec  # the only supported contract is the T+1 first-bar-open exit
    if bars.is_empty():
        return bars.with_columns(pl.lit(None, dtype=pl.Float64).alias("label"))
    rows: list[dict[str, Any]] = []
    for asset, asset_bars in _bar_index(bars).items():
        day_first = _first_bar_of_day(asset_bars)
        rows.extend(_signal_rows(asset, asset_bars, day_first, sorted(day_first)))
    if not rows:
        return bars.head(0).with_columns(pl.lit(None, dtype=pl.Float64).alias("label"))
    return pl.DataFrame(rows).sort(["asset", "date"])


def _forward_return(entry_bar: dict[str, Any], exit_bar: dict[str, Any] | None) -> float | None:
    if exit_bar is None:
        return None
    entry_open = entry_bar.get("open")
    exit_open = exit_bar.get("open")
    if entry_open is None or exit_open is None:
        return None
    entry = float(entry_open)
    if entry <= 0:
        return None
    return float(exit_open) / entry - 1.0


def purge_mask(labels: pl.DataFrame, decision_time: dt.datetime) -> pl.Series:
    """Keep only rows whose exit bar closed at or before ``decision_time``."""
    return matured_mask(labels, _comparable(decision_time))


def embargo_cutoff(
    slot_dates: pl.Series, decision_time: dt.datetime, embargo_bars: int = 0
) -> dt.datetime | None:
    """Latest label exit instant allowed by an ``embargo_bars`` decision-slot gap.

    ``slot_dates`` is the panel's bar timestamps (duplicates collapse to distinct
    decision slots).  Only slots closed at or before the decision instant count.
    A zero gap returns the decision instant itself — the plain purge rule.  A
    positive gap reserves the most recent ``embargo_bars`` closed decision slots
    and puts the boundary on the slot before them, so a label exiting inside the
    gap is excluded before the training window is cut.  ``None`` means the panel
    holds no more closed slots than the gap, so nothing may train yet.
    """
    boundary = _comparable(decision_time)
    gap = max(0, int(embargo_bars))
    if gap == 0:
        return boundary
    closed = sorted(
        {
            moment
            for value in slot_dates.drop_nulls().to_list()
            if (moment := _comparable(_as_datetime(value))) <= boundary
        }
    )
    if len(closed) <= gap:
        return None
    return closed[-(1 + gap)]


def matured_mask(labels: pl.DataFrame, cutoff: dt.datetime) -> pl.Series:
    """Keep only rows whose exit bar closed at or before a naive ``cutoff``.

    The caller supplies an already exchange-local cutoff so an embargo gap can
    move the boundary earlier by whole decision slots without re-deriving the
    clock.  ``purge_mask`` is the plain ``cutoff == decision_time`` case.
    """
    if labels.is_empty():
        return pl.Series("keep", [], dtype=pl.Boolean)
    keep = [
        exit_time is not None and _comparable(exit_time) <= cutoff
        for exit_time in labels["exit_date"].to_list()
    ]
    return pl.Series("keep", keep, dtype=pl.Boolean)


def _comparable(moment: dt.datetime) -> dt.datetime:
    """Normalise to naive exchange-local time so aware and naive instants compare.

    Bar timestamps are naive exchange-local (10:00 means the 09:30–10:00 bar),
    so an aware instant must be converted to that same clock. Converting to UTC
    instead would shift every aware decision time by the exchange offset and
    let a label whose exit had not closed yet leak into training.
    """
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(_exchange_tz()).replace(tzinfo=None)


def _exchange_tz() -> dt.tzinfo:
    from quantide.config.settings import get_timezone

    return get_timezone()


def available_to_sell(
    position: dict[str, Any],
    *,
    fill_time: dt.datetime,
) -> int:
    """Return the sellable quantity at ``fill_time`` under T+1.

    ``position`` carries ``shares`` and the ``bought_on`` date of the lot.  A lot
    bought on the fill date is not yet sellable; any earlier lot is.
    """
    shares = int(position.get("shares", 0) or 0)
    bought_on = position.get("bought_on")
    if bought_on is None:
        return max(shares, 0)
    bought_date = bought_on.date() if isinstance(bought_on, dt.datetime) else bought_on
    return 0 if bought_date >= fill_time.date() else max(shares, 0)


def sell_is_legal(
    *,
    position: dict[str, Any],
    sell_shares: int,
    fill_time: dt.datetime,
) -> bool:
    """Return whether the fill-time availability covers the sell quantity."""
    return sell_shares <= available_to_sell(position, fill_time=fill_time)


def label_frame(labels: pl.DataFrame) -> pl.DataFrame:
    """Project the label columns the tests and reports care about."""
    columns = ["date", "asset", "entry_date", "exit_date", "label"]
    present = [name for name in columns if name in labels.columns]
    return labels.select(present) if present else labels
