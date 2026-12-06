"""Isolated multi-year daily market used by the 1M local-gate journey.

Prices come unchanged from the committed 2021-2024 small daily fixture and the
committed 2024 wide-bar fixture.  Older warm-up rows deliberately retain
unavailable auxiliary fields as null; 2024 decision/execution rows carry the
fixture's actual adjustment, ST and price-limit fields.  No price is generated
or filled, and callers must pass a temporary market home.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl

from tests.e2e.support.market_seed import ASSETS_ROOT, seed_market_data

MONTHLY_ASSET = "000001.SZ"
MONTHLY_COLUMNS = (
    "date",
    "asset",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "adjust",
    "is_st",
    "up_limit",
    "down_limit",
)


def _wide_monthly_bars() -> pl.DataFrame:
    historical = (
        pl.read_parquet(ASSETS_ROOT / "bars_2021_2024.small.parquet")
        .filter(
            (pl.col("asset") == MONTHLY_ASSET)
            & (pl.col("date").dt.date() < dt.date(2024, 1, 2))
        )
        .with_columns(
            pl.col("date").cast(pl.Date),
            pl.lit(None, dtype=pl.Float64).alias("adjust"),
            pl.lit(None, dtype=pl.Boolean).alias("is_st"),
            pl.lit(None, dtype=pl.Float64).alias("up_limit"),
            pl.lit(None, dtype=pl.Float64).alias("down_limit"),
        )
        .select(MONTHLY_COLUMNS)
    )
    current = (
        pl.read_parquet(ASSETS_ROOT / "2024_bars_ext_cols.parquet")
        .filter(pl.col("asset") == MONTHLY_ASSET)
        .with_columns(pl.col("date").cast(pl.Date))
        .select(MONTHLY_COLUMNS)
    )
    return pl.concat([historical, current]).sort(["asset", "date"])


def seed_monthly_market(market_home: Path) -> Path:
    """Seed a per-user-like temporary store with 800+ real daily warm-up bars."""
    seed_market_data(market_home)
    root = Path(market_home) / "data" / "bars" / "daily"
    for path in root.rglob("*.parquet"):
        path.unlink()
    tagged = _wide_monthly_bars().with_columns(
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
    return Path(market_home)


__all__ = ["MONTHLY_ASSET", "seed_monthly_market"]
