"""Deterministic closed 30-minute bars derived from the committed daily fixture.

The wind-tunnel 30m tests need a local ``data/bars/minute30`` store whose content
is fully traceable to the repository's committed daily bars: every session gets
the eight A-share closed slots, and every bar's price path is a documented
function of that session's open/close.  Nothing is random and nothing is fetched,
so a test can explain any fill it sees.

The generator is intentionally independent of production code so a signed
minute snapshot is validated against an externally constructed market.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Sequence
from pathlib import Path

import polars as pl

#: The eight A-share 30-minute closes; a forming bar never gets one of these.
MINUTE_SLOT_TIMES: tuple[dt.time, ...] = (
    dt.time(10, 0),
    dt.time(10, 30),
    dt.time(11, 0),
    dt.time(11, 30),
    dt.time(13, 30),
    dt.time(14, 0),
    dt.time(14, 30),
    dt.time(15, 0),
)
#: Default wave that makes the fast/slow rule cross a few times in a week.
DEFAULT_PERIOD = 14
DEFAULT_AMPLITUDE = 0.015


def minute_bars_from_daily(
    daily: pl.DataFrame,
    *,
    assets: Sequence[str],
    sessions: Sequence[dt.date],
    period: int = DEFAULT_PERIOD,
    amplitude: float = DEFAULT_AMPLITUDE,
) -> pl.DataFrame:
    """Build eight closed bars per session from each session's open/close.

    Within a session the mid path moves linearly from the daily open to the
    daily close; a deterministic sine wave around that path creates the
    fast/slow crossings a 30m rule strategy trades on.  Volume is split evenly
    across the slots with a mild deterministic modulation.
    """
    frame = (
        daily.filter(
            pl.col("asset").is_in(list(assets))
            & pl.col("date").cast(pl.Date).is_in(list(sessions))
        )
        .with_columns(pl.col("date").cast(pl.Date))
        .sort(["asset", "date"])
    )
    rows: list[dict[str, object]] = []
    for keys, asset_frame in frame.group_by("asset", maintain_order=True):
        asset = str(keys[0])
        for day_index, row in enumerate(asset_frame.iter_rows(named=True)):
            for slot_index, slot in enumerate(MINUTE_SLOT_TIMES):
                index = day_index * len(MINUTE_SLOT_TIMES) + slot_index
                wave = amplitude * math.sin(2 * math.pi * index / period)
                path = (slot_index + 1) / len(MINUTE_SLOT_TIMES)
                mid = float(row["open"]) + (float(row["close"]) - float(row["open"])) * path
                close = mid * (1.0 + wave)
                open_ = mid * (1.0 + wave * 0.5)
                rows.append(
                    {
                        "date": dt.datetime.combine(row["date"], slot),
                        "asset": asset,
                        "open": open_,
                        "high": max(open_, close) * 1.002,
                        "low": min(open_, close) * 0.998,
                        "close": close,
                        "volume": float(row["volume"])
                        / len(MINUTE_SLOT_TIMES)
                        * (1.5 + math.sin(2 * math.pi * index / 7)),
                        "amount": float(row["amount"]) / len(MINUTE_SLOT_TIMES),
                    }
                )
    return pl.DataFrame(rows).with_columns(pl.col("date").cast(pl.Datetime("ms")))


def seed_minute30(market_home: Path, frame: pl.DataFrame) -> Path:
    """Write ``frame`` into the local store's yearly/monthly minute30 layout."""
    root = Path(market_home) / "data" / "bars" / "minute30"
    if root.exists():
        for path in root.rglob("*.parquet"):
            path.unlink()
    root.mkdir(parents=True, exist_ok=True)
    tagged = frame.with_columns(
        pl.col("date").dt.year().alias("_year"),
        pl.col("date").dt.month().alias("_month"),
    )
    for (year, month), part in tagged.group_by(["_year", "_month"], maintain_order=True):
        target = (
            root
            / f"partition_key_year={int(year)}"
            / f"partition_key_month={int(month):02d}"
            / "part-0.parquet"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        part.drop(["_year", "_month"]).sort(["asset", "date"]).write_parquet(target)
    return root


__all__ = [
    "DEFAULT_AMPLITUDE",
    "DEFAULT_PERIOD",
    "MINUTE_SLOT_TIMES",
    "minute_bars_from_daily",
    "seed_minute30",
]
