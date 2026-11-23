"""Local market-data seeding for end-to-end tests.

The former offline demo bundle was a packaged copy of the repository fixtures.
This module seeds the same minimal local market files from ``tests/assets`` so
tests can exercise the real data layer without any offline-bundle feature.
"""

from __future__ import annotations

import datetime
import shutil
from pathlib import Path

import polars as pl

TESTS_ROOT = Path(__file__).resolve().parents[2]
ASSETS_ROOT = TESTS_ROOT / "assets"


def _write_partitions(frame: pl.DataFrame, root: Path) -> None:
    frame = frame.with_columns(
        pl.col("date").cast(pl.Datetime).dt.year().alias("_year"),
        pl.col("date").cast(pl.Datetime).dt.month().alias("_month"),
    )
    for (year, month), part in frame.group_by(["_year", "_month"], maintain_order=True):
        target = (
            root
            / f"partition_key_year={int(year)}"
            / f"partition_key_month={int(month):02d}"
            / "part-0.parquet"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        part.drop(["_year", "_month"]).sort("date").write_parquet(
            target, compression="zstd", statistics=True
        )


def _stock_list_frame() -> pl.DataFrame:
    frame = pl.read_parquet(ASSETS_ROOT / "market_data" / "stock_list.parquet")
    return frame.with_columns(
        pl.col("list_date").cast(pl.Date),
        pl.col("delist_date").cast(pl.Date),
    )


def _merged_bars() -> pl.DataFrame:
    """Merge adjustment, limit and ST columns into the daily bar frame.

    ``daily_bars`` reads a single wide frame: OHLCV plus ``adjust``, ``up_limit``,
    ``down_limit`` and ``is_st``.  The former demo bundle stored that shape, so
    the seeded fixture must reproduce it instead of four separate files.
    """
    bars = pl.read_parquet(ASSETS_ROOT / "2024_bars.parquet").with_columns(
        pl.col("date").cast(pl.Date)
    )
    adjust = (
        pl.read_parquet(ASSETS_ROOT / "2024_adjust_factor.parquet")
        .rename({"adjust": "adjust"})
        .with_columns(pl.col("date").cast(pl.Date))
    )
    limits = pl.read_parquet(ASSETS_ROOT / "2024_limit_price.parquet").with_columns(
        pl.col("date").cast(pl.Date)
    )
    st = pl.read_parquet(ASSETS_ROOT / "2024_st_info.parquet").with_columns(
        pl.col("date").cast(pl.Date)
    )
    return (
        bars.join(adjust, on=["date", "asset"], how="left")
        .join(limits, on=["date", "asset"], how="left")
        .join(st, on=["date", "asset"], how="left")
        .with_columns(
            pl.col("adjust").fill_null(1.0).cast(pl.Float64),
            pl.col("is_st").fill_null(False).cast(pl.Boolean),
        )
    )


def _daily_basic_frame(bars: pl.DataFrame) -> pl.DataFrame:
    """Derive a deterministic market-cap proxy from fixture prices and volume."""
    return bars.select(
        pl.col("date").cast(pl.Date),
        pl.col("asset"),
        (pl.col("close") * pl.col("volume") * 100.0).alias("total_mv"),
        (pl.col("close") * pl.col("volume") * 100.0).alias("circ_mv"),
    )


def seed_market_data(market_home: Path) -> Path:
    """Seed ``market_home`` with calendar, bars, limits, adjustment and ST data."""
    data_dir = market_home / "data"
    (data_dir / "bars" / "daily").mkdir(parents=True, exist_ok=True)
    (data_dir / "limit_price").mkdir(parents=True, exist_ok=True)
    (data_dir / "bars" / "index").mkdir(parents=True, exist_ok=True)
    (data_dir / "index_weight").mkdir(parents=True, exist_ok=True)
    (data_dir / "bars" / "minute30").mkdir(parents=True, exist_ok=True)

    shutil.copy2(ASSETS_ROOT / "baseline_calendar.parquet", data_dir / "calendar.parquet")
    _stock_list_frame().write_parquet(data_dir / "stock_list.parquet")

    bars = _merged_bars()
    _write_partitions(bars, data_dir / "bars" / "daily")

    adjust = pl.read_parquet(ASSETS_ROOT / "2024_adjust_factor.parquet").rename(
        {"adjust": "adj_factor"}
    )
    adjust.write_parquet(data_dir / "adj_factor.parquet")

    _write_partitions(
        pl.read_parquet(ASSETS_ROOT / "2024_limit_price.parquet"),
        data_dir / "limit_price",
    )
    pl.read_parquet(ASSETS_ROOT / "2024_st_info.parquet").write_parquet(
        data_dir / "stock_status_pit.parquet"
    )
    _daily_basic_frame(bars).write_parquet(data_dir / "daily_basic.parquet")
    return market_home


def market_data_ready(market_home: Path) -> bool:
    """Return whether ``market_home`` already contains seeded daily bars."""
    root = market_home / "data" / "bars" / "daily"
    return root.is_dir() and any(root.rglob("*.parquet"))


def latest_bar_date(market_home: Path) -> datetime.date:
    """Return the last seeded daily bar date (used for demo-era test defaults)."""
    root = market_home / "data" / "bars" / "daily"
    latest = None
    for path in root.rglob("*.parquet"):
        frame = pl.read_parquet(path, columns=["date"])
        if frame.is_empty():
            continue
        value = frame["date"].max()
        if latest is None or value > latest:
            latest = value
    if latest is None:
        raise ValueError(f"no seeded daily bars under {root}")
    return latest.date() if isinstance(latest, datetime.datetime) else latest


__all__ = ["latest_bar_date", "market_data_ready", "seed_market_data"]
