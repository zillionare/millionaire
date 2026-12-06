"""Write canonical provider data into the local standard storage.

Two destinations, one schema:

* the merged daily partition (``data/bars/daily``) carries auxiliary columns
  when the bar row exists, so existing consumers keep reading one file; and
* ``data/aux/<dataset>`` holds rows whose daily bar is absent, so a provider
  that only serves one auxiliary dataset can still persist.

The read merge is deterministic and status-aware; see ``merge_aux``.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

from quantide.config.paths import normalize_data_home
from quantide.core.atomic_files import write_parquet
from quantide.data.datasets.schema import (
    STATUS_NOT_APPLICABLE,
    STATUS_OK,
    STATUS_UNPUBLISHED,
    DatasetId,
    schema_for,
)

#: Auxiliary dataset -> (value columns, status column) in the merged daily row.
DAILY_AUX_COLUMNS: dict[str, tuple[tuple[str, ...], str]] = {
    "st_status": (("is_st",), "st_status"),
    "limit_price": (("up_limit", "down_limit"), "limit_status"),
    "adj_factor": (("adjust",), "adj_status"),
}

AUX_DATASETS: tuple[DatasetId, ...] = ("st_status", "limit_price", "adj_factor", "security_history")


class SyncError(ValueError):
    """A sync request cannot be honoured as asked."""


@dataclass(frozen=True)
class SyncResult:
    """What one dataset write actually did."""

    dataset: DatasetId
    rows_written: int
    rows_merged_into_daily: int
    rows_written_to_aux: int
    skipped: tuple[str, ...] = ()
    rows_received: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "rows_written": self.rows_written,
            "rows_merged_into_daily": self.rows_merged_into_daily,
            "rows_written_to_aux": self.rows_written_to_aux,
            "skipped": list(self.skipped),
            "rows_received": self.rows_received,
        }


def data_home_path(home: str | Path | None = None) -> Path:
    return Path(normalize_data_home(home))


def aux_root(dataset: DatasetId, home: str | Path | None = None) -> Path:
    if dataset not in AUX_DATASETS:
        raise SyncError(f"{dataset} 没有 aux 存储")
    return data_home_path(home) / "data" / "aux" / dataset.replace(":", "_")


def _partition_dirs(frame: pl.DataFrame, date_column: str) -> dict[tuple[int, int], pl.DataFrame]:
    if frame.is_empty():
        return {}
    dates = frame[date_column].cast(pl.Date)
    frame = frame.with_columns(dates.alias("_day"))
    grouped: dict[tuple[int, int], pl.DataFrame] = {}
    frame = frame.with_columns(
        pl.col("_day").dt.year().alias("_year"), pl.col("_day").dt.month().alias("_month")
    )
    for (year, month), chunk in frame.group_by(["_year", "_month"], maintain_order=True):
        grouped[(int(year), int(month))] = chunk.drop(["_year", "_month", "_day"])
    return grouped


def _partition_file(root: Path, year: int, month: int) -> Path:
    year_dir = root / f"partition_key_year={year}"
    return year_dir / f"partition_key_month={month:02d}" / "part-0.parquet"


def write_aux(dataset: DatasetId, frame: pl.DataFrame, home: str | Path | None = None) -> int:
    """Write auxiliary rows into year/month partitions, replacing each partition."""
    root = aux_root(dataset, home)
    schema = schema_for(dataset)
    date_column = "date" if "date" in schema.columns else "valid_from"
    written = 0
    for (year, month), chunk in _partition_dirs(frame, date_column).items():
        target = _partition_file(root, year, month)
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = pl.read_parquet(target) if target.exists() else None
        keys = list(schema.primary_key)
        merged = chunk if existing is None else _upsert(existing, chunk, keys)
        write_parquet(merged.sort(list(schema.primary_key)), target)
        written += chunk.height
    return written


def _upsert(existing: pl.DataFrame, incoming: pl.DataFrame, key: list[str]) -> pl.DataFrame:
    """Replace matching keys, keeping every other row, without duplicating keys."""
    keys = [name for name in key if name in existing.columns and name in incoming.columns]
    if not keys:
        return pl.concat([existing, incoming], how="diagonal_relaxed")
    marker = existing.join(incoming.select(keys).unique(), on=keys, how="anti")
    combined = pl.concat([marker, incoming], how="diagonal_relaxed")
    return combined.unique(subset=keys, keep="last", maintain_order=True)


def read_aux(
    dataset: DatasetId,
    home: str | Path | None = None,
    *,
    start: dt.date | None = None,
    end: dt.date | None = None,
) -> pl.DataFrame:
    """Read every aux partition, optionally bounded by date."""
    root = aux_root(dataset, home)
    if not root.exists():
        return schema_for(dataset).empty()
    files = sorted(root.rglob("*.parquet"))
    if not files:
        return schema_for(dataset).empty()
    frame = pl.concat([pl.read_parquet(path) for path in files], how="diagonal_relaxed")
    schema = schema_for(dataset)
    date_column = "date" if "date" in schema.columns else "valid_from"
    if start is not None:
        frame = frame.filter(pl.col(date_column).cast(pl.Date) >= start)
    if end is not None:
        frame = frame.filter(pl.col(date_column).cast(pl.Date) <= end)
    return frame.sort(list(schema.primary_key))


def daily_columns_for(dataset: DatasetId, frame: pl.DataFrame) -> pl.DataFrame:
    """Project an auxiliary dataset onto the merged daily column names."""
    values, status = DAILY_AUX_COLUMNS[dataset]
    keep = ["date", "asset", "status", *values]
    present = [name for name in keep if name in frame.columns]
    if frame.is_empty():
        columns = schema_for(dataset).columns
        typed = {name: dtype for name, dtype in columns.items() if name in keep}
        empty = pl.DataFrame(schema=typed).drop("status")
        return empty.with_columns(pl.lit(None, dtype=pl.Utf8).alias(status))
    projection = frame.select(present)
    if "status" in projection.columns:
        return projection.rename({"status": status})
    return projection.with_columns(pl.lit(STATUS_OK).alias(status))


def merge_aux(
    daily: pl.DataFrame,
    aux: pl.DataFrame,
    *,
    dataset: DatasetId,
) -> pl.DataFrame:
    """Merge auxiliary columns into daily rows under the status-aware rule.

    1. daily ``ok`` wins;
    2. daily ``unpublished`` yields to a non-null aux value;
    3. daily ``no_permission`` / ``not_applicable`` is never overwritten;
    4. a daily row with no aux entry is left untouched.
    """
    values, status = DAILY_AUX_COLUMNS[dataset]
    if daily.is_empty():
        return daily
    if status not in daily.columns:
        daily = daily.with_columns(pl.lit(STATUS_UNPUBLISHED).alias(status))
    for column in values:
        if column not in daily.columns:
            daily = daily.with_columns(pl.lit(None, dtype=pl.Float64).alias(column))
    projection = daily_columns_for(dataset, aux)
    if projection.is_empty():
        return daily
    joined = daily.join(projection, on=["date", "asset"], how="left", suffix="_aux")
    take_aux = pl.col(status) == STATUS_UNPUBLISHED
    for column in values:
        aux_column = f"{column}_aux"
        if aux_column not in joined.columns:
            continue
        take = take_aux & pl.col(aux_column).is_not_null()
        joined = joined.with_columns(
            pl.when(take).then(pl.col(aux_column)).otherwise(pl.col(column)).alias(column)
        ).drop(aux_column)
    aux_status = f"{status}_aux"
    if aux_status in joined.columns:
        joined = joined.with_columns(
            pl.when(take_aux & pl.col(aux_status).is_not_null())
            .then(pl.col(aux_status))
            .otherwise(pl.col(status))
            .alias(status)
        ).drop(aux_status)
    return joined


def aux_shadowed(daily: pl.DataFrame, aux: pl.DataFrame, dataset: DatasetId) -> int:
    """Count rows where both sides hold a definite value (redundant writes)."""
    values, status = DAILY_AUX_COLUMNS[dataset]
    if daily.is_empty() or aux.is_empty() or status not in daily.columns:
        return 0
    ok_daily = daily.filter(pl.col(status) == STATUS_OK)
    if ok_daily.is_empty():
        return 0
    projection = daily_columns_for(dataset, aux).filter(
        pl.col(status).is_in([STATUS_OK, STATUS_NOT_APPLICABLE])
    )
    if projection.is_empty():
        return 0
    return ok_daily.join(projection, on=["date", "asset"], how="inner").height
