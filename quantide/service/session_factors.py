"""Use only dated adjustment factors for the backtest's reinvestment approximation."""

import datetime as dt
import math
from collections import defaultdict

from loguru import logger

from quantide.data.models import Position
from quantide.data.models.daily_bars import daily_bars
from quantide.service.strategy_tracking import TrackingStore


def _references(
    assets: list[str], previous: dt.date, day: dt.date
) -> dict[str, dict[dt.date, float]]:
    """Prefer the dated opening feed. Do not require a closing price on the new day."""
    from quantide.data.opening_factors import opening_factors

    factors: dict[str, dict[dt.date, float]] = defaultdict(dict)
    for stamp in (previous, day):
        values = opening_factors.read(stamp)
        for asset in assets:
            if asset in values:
                factors[asset][stamp] = values[asset]
    missing = [asset for asset in assets if len(factors[asset]) < 2]
    if missing:
        _supplement_history(factors, missing, previous, day)
    return factors


def _supplement_history(
    factors: dict[str, dict[dt.date, float]], missing: list[str], previous: dt.date, day: dt.date
) -> None:
    try:
        frame = daily_bars.get_close_adjust_factor(missing, previous, day)
        history: dict[str, dict[dt.date, float]] = defaultdict(dict)
        for row in frame.iter_rows(named=True):
            value = float(row.get("adjust") or 0)
            if row["date"] in (previous, day) and value > 0 and math.isfinite(value):
                history[row["asset"]][row["date"]] = value
        for asset in missing:
            # Never divide a cached Tushare factor by a lone historical row:
            # a user may have changed providers and their cumulative bases differ.
            if len(history[asset]) == 2 and factors[asset].items() <= history[asset].items():
                factors[asset] = history[asset]
    except Exception as exc:
        logger.warning("{} 缺少持仓复权因子: {}", day, exc)


def apply_factors(held: dict[str, Position], previous: dt.date, day: dt.date) -> set[str]:
    """Return symbols lacking a defensible ratio; never derive one from a price gap."""
    if not held or previous >= day:
        return set()
    from quantide.service.backtest_broker import _adjust_held_position_factors

    factors = _references(list(held), previous, day)
    _adjust_held_position_factors(held, factors, previous, day)
    return {asset for asset in held if len(factors[asset]) != 2}


def roll_paper_positions(positions: dict[str, Position], today: dt.date) -> set[str]:
    """Release T+1 independently; only advance the basis date after confirmation."""
    groups: dict[dt.date, dict[str, Position]] = defaultdict(dict)
    for asset, position in positions.items():
        if position.dt < today:
            groups[position.dt][asset] = position
    missing: set[str] = set()
    for previous, held in groups.items():
        missing.update(apply_factors(held, previous, today))
        for asset, position in held.items():
            position.avail = position.shares
            if asset not in missing:
                position.dt = today
    return missing


def record_factor_gap(
    store: TrackingStore, portfolio: str, day: dt.date, missing: set[str]
) -> None:
    """Keep missing evidence visible even after closing the position or restarting."""
    if not missing:
        return
    with store._connect() as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS tracking_factor_gaps (
              portfolio_id TEXT, day TEXT, asset TEXT, PRIMARY KEY(portfolio_id, day, asset))""")
        connection.executemany(
            "INSERT OR IGNORE INTO tracking_factor_gaps VALUES (?,?,?)",
            [(portfolio, day.isoformat(), asset) for asset in missing],
        )


def factor_notice(store: TrackingStore, portfolio: str) -> str:
    """Expose a conservative warning without silently correcting existing history."""
    with store._connect() as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='tracking_factor_gaps'"
        ).fetchone():
            return ""
        row = connection.execute(
            "SELECT day, asset FROM tracking_factor_gaps WHERE portfolio_id=? ORDER BY day LIMIT 1",
            (portfolio,),
        ).fetchone()
    if row:
        return f"{row[0]} 起存在未确认的复权因子（如 {row[1]}），后续净值不能直接比较。"
    return ""
