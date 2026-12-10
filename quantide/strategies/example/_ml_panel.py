"""Panel and universe-window bookkeeping for the LightGBM 1D example strategy.

A decision may only read bars that were closed at its signal instant.  The
backtest bar view enforces that causally, so a panel prefetched "through the end
of the rebalance window" really ends at the signal date the run is executing.
The panel's own maximum date is therefore the only truthful right edge, and a
panel whose last bar precedes a signal date is stale even though it was fetched
for a window that nominally contains it.

Universe selection is the part that legitimately outlives one session: the pool
is rebalanced every ``universe_rebalance_days`` sessions and must be computed
from bars visible on its own build day.  It is cached next to the panel so a
restored panel keeps the pool it was actually built with.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any

import polars as pl

from quantide.core.enums import FrameType
from quantide.data.models.daily_basic import daily_basic


@dataclass(frozen=True)
class PanelCacheEntry:
    """A cached normalized panel plus the universe window it was built for."""

    panel: pl.DataFrame
    universe_start: datetime.date
    universe_end: datetime.date
    universe_assets: list[str] | None = field(default=None)


def panel_date_bounds(
    panel: pl.DataFrame | None,
) -> tuple[datetime.date, datetime.date] | None:
    """Return the first and last bar date actually present in ``panel``."""
    if panel is None or panel.is_empty() or "date" not in panel.columns:
        return None
    values = panel["date"].cast(pl.Date).drop_nulls()
    if values.is_empty():
        return None
    first = values.min()
    last = values.max()
    if not isinstance(first, datetime.date) or not isinstance(last, datetime.date):
        return None
    return first, last


def panel_covers(panel: pl.DataFrame | None, signal_date: datetime.date) -> bool:
    """Whether ``panel`` already contains the bar a decision on ``signal_date`` reads."""
    bounds = panel_date_bounds(panel)
    return bounds is not None and bounds[0] <= signal_date <= bounds[1]


def window_contains(
    start: datetime.date | None,
    end: datetime.date | None,
    signal_date: datetime.date,
) -> bool:
    """Whether ``signal_date`` falls inside the cached universe window."""
    return start is not None and end is not None and start <= signal_date <= end


def _strategy_calendar() -> Any:
    """Resolve the calendar through the strategy module so reloads stay coherent."""
    from quantide.strategies.example import lightgbm_1d

    return lightgbm_1d.calendar


def _init_frame(strategy: Any, signal_date: datetime.date) -> pl.DataFrame | None:
    """Load the trailing cross-section used to select the pool, or ``None``."""
    frame = strategy._load_bars(
        _strategy_calendar().shift(signal_date, -25, FrameType.DAY), signal_date
    )
    if not isinstance(frame, pl.DataFrame) or frame.is_empty():
        return None
    return frame.with_columns(pl.col("date").cast(pl.Date))


def _with_pit_market_cap(frame: pl.DataFrame) -> pl.DataFrame:
    """Attach point-in-time caps, carrying the last settled value forward."""
    frame = daily_basic.attach(frame)
    if "total_mv" not in frame.columns:
        return frame
    fill_cols = [col for col in ("total_mv", "circ_mv") if col in frame.columns]
    return frame.sort(["asset", "date"]).with_columns(
        [pl.col(col).forward_fill().over("asset") for col in fill_cols]
    )


def _select_pit_universe(strategy: Any, init_bars: pl.DataFrame) -> list[str]:
    """Run the configured universe mode on the completed bars of one session."""
    from quantide.strategies.example import lightgbm_1d

    latest: datetime.date = init_bars["date"].max()  # type: ignore[assignment]
    return list(
        lightgbm_1d._filter_universe(
            init_bars,
            latest,
            strategy.universe_size,
            mode=strategy.universe_mode,
            trim_pct=strategy.market_cap_trim_pct,
            holdings=strategy._held_assets(latest),
            index_codes=strategy.index_pool_codes,
            universe_filter=strategy.universe_filter,
            fill_timing=strategy.fill_timing,
            diagnostics=strategy._universe_diagnostics,
            seed=strategy.universe_seed,
        )
    )


def _select_universe_now(strategy: Any, signal_date: datetime.date) -> list[str] | None:
    """Compute this window's pool strictly from bars closed on ``signal_date``.

    Returns ``None`` when no selection can be made (no visible bars or an empty
    pool), which the caller records as an empty panel.
    """
    if strategy.custom_assets:
        return list(strategy.custom_assets)
    init_bars = _init_frame(strategy, signal_date)
    if init_bars is None:
        return None
    universe_assets = _select_pit_universe(strategy, _with_pit_market_cap(init_bars))
    if not universe_assets:
        return None
    strategy._live_universe_assets = set(universe_assets)
    latest = init_bars["date"].max()
    strategy.log(
        f"Universe selected on {latest!s}: "
        f"{len(universe_assets)} assets, mode={strategy.universe_mode}"
    )
    return universe_assets


def select_universe(strategy: Any, signal_date: datetime.date) -> list[str] | None:
    """Return the pool for ``signal_date``, rebalancing only at window ends.

    The selected pool is reused for ``universe_rebalance_days`` sessions after
    its build day, exactly like the point-in-time selection it replaces, while
    the feature panel itself is refreshed whenever a new session becomes
    visible.
    """
    if strategy.custom_assets:
        return list(strategy.custom_assets)
    if strategy._universe_assets is not None and window_contains(
        strategy._universe_start, strategy._universe_end, signal_date
    ):
        strategy._live_universe_assets = set(strategy._universe_assets)
        return list(strategy._universe_assets)
    assets = _select_universe_now(strategy, signal_date)
    if assets is None:
        return None
    strategy._universe_start = signal_date
    strategy._universe_end = strategy._universe_window_end(signal_date)
    strategy._universe_assets = list(assets)
    return assets


def remember_panel(
    strategy: Any,
    panel: pl.DataFrame,
    signal_date: datetime.date,
    universe_assets: list[str] | None,
) -> None:
    """Point the instance at ``panel`` and record its real right edge.

    ``_panel_end`` is the newest bar the panel actually carries, never the
    prefetch window end: the backtest bar view stops at the signal instant, so a
    future ``fetch_end`` would make every later session reuse stale data.
    """
    strategy._cached_norm_panel = panel
    strategy._panel_start = signal_date
    bounds = panel_date_bounds(panel)
    strategy._panel_end = bounds[1] if bounds is not None else signal_date


def store_panel_entry(
    strategy: Any,
    panel: pl.DataFrame,
    panel_key: tuple[Any, ...],
    signal_date: datetime.date,
) -> None:
    """Cache the normalized panel for ``signal_date`` with its universe window."""
    from quantide.strategies.example._ml_support import _PANEL_CACHE, _PANEL_CACHE_MAX

    if len(_PANEL_CACHE) >= _PANEL_CACHE_MAX:
        _PANEL_CACHE.pop(next(iter(_PANEL_CACHE)))
    _PANEL_CACHE[panel_key] = PanelCacheEntry(
        panel=panel,
        universe_start=strategy._universe_start or signal_date,
        universe_end=strategy._universe_end or signal_date,
        universe_assets=list(strategy._universe_assets or []) or None,
    )


def restore_panel_entry(
    strategy: Any,
    entry: PanelCacheEntry,
    signal_date: datetime.date,
) -> None:
    """Adopt a cached panel only when it reaches the requested signal date."""
    remember_panel(strategy, entry.panel, signal_date, entry.universe_assets)
    strategy._universe_start = entry.universe_start
    strategy._universe_end = entry.universe_end
    strategy._universe_assets = list(entry.universe_assets or []) or None
    strategy._live_universe_assets = set(entry.universe_assets or ())


__all__ = [
    "PanelCacheEntry",
    "panel_covers",
    "panel_date_bounds",
    "remember_panel",
    "restore_panel_entry",
    "select_universe",
    "store_panel_entry",
    "window_contains",
]
