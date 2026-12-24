"""Bounded local evidence for the single-point provider splice."""

from collections import defaultdict
from pathlib import Path

import polars as pl

from quantide.data.datasets.store import daily_bars_root


def _sources(home: str | Path | None) -> dict[int, list[pl.LazyFrame]]:
    """Index actual months, including legacy files with overlapping ranges."""
    months: dict[int, list[pl.LazyFrame]] = defaultdict(list)
    month = pl.col("date").dt.strftime("%Y%m").cast(pl.Int32)
    for path in sorted(daily_bars_root(home).rglob("*.parquet")):
        source = pl.scan_parquet(path, hive_partitioning=False)
        adjust = pl.col("adjust") if "adjust" in source.collect_schema() else pl.lit(None)
        source = source.select(
            pl.col("date").cast(pl.Date),
            pl.col("asset").cast(pl.String),
            adjust.cast(pl.Float64).alias("adjust"),
        )
        for key in source.select(month.drop_nulls().unique()).collect().to_series():
            months[key].append(source.filter(month == key))
    return months


def _summarize_month(parts: list[pl.LazyFrame]) -> pl.DataFrame:
    """Match read_daily_bars' last-write rule before checking old factors."""
    frame = pl.concat(parts).collect().unique(["date", "asset"], keep="last")
    factor = pl.col("adjust")
    return (
        frame.sort("date")
        .group_by("asset")
        .agg(
            pl.col("date").min().alias("_first"),
            pl.col("date").max().alias("_last"),
            pl.len().alias("_rows"),
            factor.count().alias("_adjust_rows"),
            ((factor <= 0) | ~factor.is_finite()).any().alias("_invalid"),
            pl.col("date").filter(factor.is_not_null()).last(),
            factor.drop_nulls().last(),
        )
    )


def factor_history(home: str | Path | None) -> pl.DataFrame:
    """Keep only monthly counts, validity and last non-null point per asset."""
    sources = _sources(home)
    if not sources:
        return pl.DataFrame(schema={"asset": pl.String, "date": pl.Date, "adjust": pl.Float64})
    summaries = [_summarize_month(sources[key]) for key in sorted(sources)]
    return (
        pl.concat(summaries)
        .sort("_last")
        .group_by("asset", maintain_order=True)
        .agg(
            pl.col("_first").min(),
            pl.col("_last").max(),
            pl.col("_rows", "_adjust_rows").sum(),
            pl.col("_invalid").any(),
            pl.col("date", "adjust").drop_nulls().last(),
        )
    )
