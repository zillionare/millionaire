"""Write canonical provider data into the local standard storage.

The daily bar table (``data/bars/daily``) keeps one fixed 12-column physical
layout declared by ``DAILY_STORAGE_SCHEMA`` (OHLCVA + adjust + is_st +
up_limit/down_limit); every partition shares that layout.  Provider daily
sync joins ``bars:1d`` + ``adj_factor`` + ``limit_price`` (+ ``st_status`` when
available) in memory before one atomic partition write, so no half-written row
or invented factor ever lands on disk.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

from quantide.config.paths import normalize_data_home
from quantide.core.atomic_files import write_parquet
from quantide.data.datasets.schema import (
    DAILY_STORAGE_SCHEMA,
    STATUS_NOT_APPLICABLE,
    STATUS_OK,
    STATUS_UNPUBLISHED,
    DatasetId,
    schema_for,
)
from quantide.data.schema_projection import project_schema as _canonical_columns

#: Legacy auxiliary dataset -> (value columns, status column) in the old merged row.
#: Kept for the optional compatibility datasets; the minimum daily table does not
#: use these columns.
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


#: Daily columns that are never overwritten by a bars sync.  The minimum
#: contract has no auxiliary columns, so this is intentionally empty; optional
#: legacy datasets are stored separately.
DAILY_PRESERVED_AUX_COLUMNS: tuple[str, ...] = ()
_DAILY_CASTS: dict[str, Any] = dict(DAILY_STORAGE_SCHEMA)
_DAILY_ORDER: tuple[str, ...] = tuple(_DAILY_CASTS)


def daily_bars_root(home: str | Path | None = None) -> Path:
    """Return the daily bar directory under the configured data home."""
    return data_home_path(home) / "data" / "bars" / "daily"


def _canonical_daily(frame: pl.DataFrame) -> pl.DataFrame:
    """Project a daily frame onto the exact 12-column physical schema.

    Missing columns are added as typed NULLs so every year/month partition has
    one width and one field set.  Extra metadata columns are dropped.
    """
    if frame.is_empty() and not frame.columns:
        return pl.DataFrame(schema=_DAILY_CASTS)
    present = [name for name in _DAILY_ORDER if name in frame.columns]
    projection = frame.select(present) if present else frame.clear()
    expressions = [
        pl.col(name).cast(dtype).alias(name)
        for name, dtype in _DAILY_CASTS.items()
        if name in projection.columns
    ]
    if expressions:
        projection = projection.with_columns(expressions)
    missing = [name for name in _DAILY_ORDER if name not in projection.columns]
    if missing:
        projection = projection.with_columns(
            [pl.lit(None, dtype=_DAILY_CASTS[name]).alias(name) for name in missing]
        )
    return projection.select(_DAILY_ORDER)


def read_daily_bars(home: str | Path | None = None) -> pl.DataFrame:
    """Read every daily partition with the canonical 12-column projection."""
    root = daily_bars_root(home)
    files = sorted(root.rglob("*.parquet")) if root.exists() else []
    if not files:
        return pl.DataFrame(schema=_DAILY_CASTS)
    frames = [_canonical_daily(pl.read_parquet(path)) for path in files]
    combined = pl.concat(frames, how="vertical")
    return (
        combined.unique(["date", "asset"], keep="last", maintain_order=True).sort(["date", "asset"])
        if not combined.is_empty()
        else combined
    )


def _rebase_partition(
    path: Path,
    index: int,
    multipliers: dict[str, float],
    backup_root: Path | None,
    backups: dict[str, str],
) -> dict[str, int]:
    """Rewrite one partition's ``adjust`` after recording its backup bytes."""
    from quantide.data.datasets.factor_switch import apply_multipliers

    updated, changed = apply_multipliers(_canonical_daily(pl.read_parquet(path)), multipliers)
    if not changed:
        return {}
    if backup_root is not None:
        target = backup_root / f"{index:04d}-{path.name}"
        target.write_bytes(path.read_bytes())
        backups[str(path)] = str(target)
    write_parquet(updated.sort(["date", "asset"]), path)
    return changed


def rebase_daily_adjust(
    multipliers: dict[str, float],
    home: str | Path | None = None,
    *,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Multiply old daily ``adjust`` values by per-asset constants atomically.

    Only ``adjust`` is changed; all other columns and values stay untouched.
    When ``backup_dir`` is given, every touched partition is copied there before
    the rewrite so a later switch failure can restore the exact original bytes.
    Returns rewritten row counts per asset and the backup mapping.
    """
    root = daily_bars_root(home)
    files = sorted(root.rglob("*.parquet")) if root.exists() else []
    counts: dict[str, int] = {}
    backups: dict[str, str] = {}
    if not files or not multipliers:
        return {"rewritten_rows": {}, "touched_files": 0, "backups": backups}
    backup_root = Path(backup_dir) if backup_dir is not None else None
    if backup_root is not None:
        backup_root.mkdir(parents=True, exist_ok=True)
    try:
        for index, path in enumerate(files):
            changed = _rebase_partition(path, index, multipliers, backup_root, backups)
            for asset, count in changed.items():
                counts[asset] = counts.get(asset, 0) + int(count)
    except Exception:
        restore_daily_backups(backups)
        raise
    return {
        "rewritten_rows": counts,
        "touched_files": len(backups) if backup_root is not None else sum(1 for _ in counts),
        "backups": backups,
    }


def restore_daily_backups(backups: Mapping[str, str]) -> int:
    """Restore partition files from a rebase backup mapping."""
    restored = 0
    for original, backup in backups.items():
        source = Path(backup)
        if not source.is_file():
            continue
        target = Path(original)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".restore.tmp")
        temporary.write_bytes(source.read_bytes())
        temporary.replace(target)
        restored += 1
    return restored


def _upsert_daily(existing: pl.DataFrame, incoming: pl.DataFrame) -> pl.DataFrame:
    """Replace matching keys with the incoming rows, keeping all other keys."""
    keys = ["date", "asset"]
    if not {"date", "asset"} <= set(existing.columns) or not {"date", "asset"} <= set(
        incoming.columns
    ):
        combined = pl.concat([existing, incoming], how="diagonal_relaxed")
        key_columns = [name for name in keys if name in combined.columns]
        return combined.unique(subset=key_columns, keep="last")
    unmatched = existing.join(incoming.select(keys).unique(), on=keys, how="anti")
    combined = pl.concat([unmatched, incoming], how="diagonal_relaxed")
    return combined.unique(subset=keys, keep="last", maintain_order=True)


class DailyWriteRefused(ValueError):
    """A daily row is incomplete and must not be written half-filled."""


_DAILY_REQUIRED_COLUMNS: tuple[str, ...] = tuple(
    name for name in DAILY_STORAGE_SCHEMA if name != "is_st"
)


def require_complete_daily(frame: pl.DataFrame) -> None:
    """Refuse writing any row missing OHLCVA, a positive adjust or both limits."""
    if frame.is_empty():
        return
    missing = [
        name
        for name in _DAILY_REQUIRED_COLUMNS
        if name not in frame.columns or frame[name].null_count() > 0
    ]
    if missing:
        raise DailyWriteRefused("日线合表缺少必需字段（拒绝写入半截行）：" + "、".join(missing))
    for name in ("adjust", "up_limit", "down_limit"):
        values = frame[name]
        if not bool(values.is_finite().all()) or bool((values <= 0).any()):
            raise DailyWriteRefused(f"日线合表的 {name} 必须为有限正数，绝不用 1.0 替代缺失")


def write_daily_bars(frame: pl.DataFrame, home: str | Path | None = None) -> int:
    """Upsert daily bars into year/month partitions using the fixed 12-column schema.

    Returns the number of incoming rows written (including updates of existing
    keys).  Every partition is rewritten in the same canonical layout.
    """
    root = daily_bars_root(home)
    canonical = _canonical_daily(frame)
    require_complete_daily(canonical)
    written = 0
    for (year, month), chunk in _partition_dirs(canonical, "date").items():
        target = _partition_file(root, year, month)
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = _canonical_daily(pl.read_parquet(target)) if target.exists() else None
        merged = chunk if existing is None else _upsert_daily(existing, chunk)
        sort_keys = [name for name in ("date", "asset") if name in merged.columns]
        if sort_keys:
            merged = merged.sort(sort_keys)
        write_parquet(merged, target)
        written += chunk.height
    return written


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


def merge_daily_parts(
    bars: pl.DataFrame,
    adjust: pl.DataFrame,
    limit: pl.DataFrame,
    st: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """Join pure OHLCVA bars with adjust/limit(/ST) into the fixed 12-column row."""
    base = bars.select(["date", "asset", "open", "high", "low", "close", "volume", "amount"])
    if base.is_empty():
        return pl.DataFrame(schema=_DAILY_CASTS)
    factors = _canonical_aux_values(adjust, "adjust")
    limits = _canonical_aux_values(limit, "up_limit", "down_limit")
    joined = base.join(factors, on=["date", "asset"], how="left").join(
        limits, on=["date", "asset"], how="left"
    )
    if st is not None and not st.is_empty() and {"date", "asset", "is_st"} <= set(st.columns):
        flags = st.select(
            pl.col("date").cast(pl.Date).alias("date"),
            pl.col("asset").cast(pl.Utf8).alias("asset"),
            pl.col("is_st").cast(pl.Boolean).alias("is_st"),
        ).unique(["date", "asset"], keep="last")
        joined = joined.join(flags, on=["date", "asset"], how="left")
    else:
        joined = joined.with_columns(pl.lit(None, dtype=pl.Boolean).alias("is_st"))
    require_complete_daily(joined)
    return _canonical_daily(joined).sort(["date", "asset"])


def _canonical_aux_values(frame: pl.DataFrame, *columns: str) -> pl.DataFrame:
    if frame is None or frame.is_empty() or not {"date", "asset"} <= set(frame.columns):
        schema: dict[str, Any] = {"date": pl.Date, "asset": pl.Utf8}
        schema.update({name: pl.Float64 for name in columns})
        return pl.DataFrame(schema=schema)
    present = ["date", "asset"] + [name for name in columns if name in frame.columns]
    projection = frame.select(present).with_columns(
        pl.col("date").cast(pl.Date), pl.col("asset").cast(pl.Utf8)
    )
    for name in columns:
        if name not in projection.columns:
            projection = projection.with_columns(pl.lit(None, dtype=pl.Float64).alias(name))
        else:
            projection = projection.with_columns(pl.col(name).cast(pl.Float64).alias(name))
    return projection.unique(["date", "asset"], keep="last")


def write_minute_bars(frame: pl.DataFrame, home: str | Path | None = None) -> int:
    """Upsert 30-minute bars into year partitions using the 8-column schema."""
    root = data_home_path(home) / "data" / "bars" / "minute30"
    schema = dict(schema_for("bars:30m").columns)
    canonical = _canonical_columns(frame, schema)
    written = 0
    for (year, _month), chunk in _partition_dirs(canonical, "date").items():
        target = root / f"partition_key_year={year}" / "part-0.parquet"
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = _canonical_columns(pl.read_parquet(target), schema) if target.exists() else None
        merged = chunk if existing is None else _upsert(existing, chunk, ["date", "asset"])
        write_parquet(merged.sort(["date", "asset"]), target)
        written += chunk.height
    return written


def write_calendar(frame: pl.DataFrame, home: str | Path | None = None) -> int:
    """Merge a provider calendar into ``data/calendar.parquet``.

    The legacy Calendar model reads a ``date``/``is_open`` table (with an
    optional ``prev`` column); provider rows carry the richer dataset schema.
    Conflicting ``is_open`` values for the same date are refused rather than
    silently choosing one exchange.
    """
    schema = dict(schema_for("calendar").columns)
    incoming = _canonical_columns(frame, schema)
    if incoming.is_empty():
        return 0
    target = data_home_path(home) / "data" / "calendar.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: pl.DataFrame | None = None
    if target.exists():
        existing = pl.read_parquet(target)
    merged = incoming
    if existing is not None and "date" in existing.columns:
        if "exchange" in existing.columns:
            existing = existing.select(
                [name for name in ("date", "is_open") if name in existing.columns]
            ).unique("date")
        merged = _upsert(existing, incoming.select(["date", "is_open"]), ["date"])
    merged = _canonical_columns(merged, {"date": pl.Date, "is_open": pl.Boolean})
    merged = merged.with_columns(pl.col("is_open").cast(pl.Boolean)).sort("date")
    if merged["date"].is_duplicated().any():
        conflicts = (
            merged.group_by("date")
            .agg(pl.col("is_open").n_unique().alias("variants"))
            .filter(pl.col("variants") > 1)
        )
        if not conflicts.is_empty():
            raise SyncError("日历在多个交易所的 is_open 冲突")
        merged = merged.unique("date", keep="first")
    write_parquet(merged, target)
    return incoming.height


def read_security_list(home: str | Path | None = None) -> pl.DataFrame:
    """Read the merged local security master with the canonical projection."""
    schema = dict(schema_for("security_list").columns)
    target = data_home_path(home) / "data" / "stock_list.parquet"
    if not target.exists():
        return schema_for("security_list").empty()
    return _canonical_columns(pl.read_parquet(target), schema)


def write_security_list(frame: pl.DataFrame, home: str | Path | None = None) -> int:
    """Merge a provider security list into ``data/stock_list.parquet``."""
    schema = dict(schema_for("security_list").columns)
    incoming = _canonical_columns(frame, schema)
    if incoming.is_empty():
        return 0
    target = data_home_path(home) / "data" / "stock_list.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = pl.read_parquet(target) if target.exists() else None
    merged = (
        incoming
        if existing is None
        else _upsert(_canonical_columns(existing, schema), incoming, ["asset"])
    )
    write_parquet(merged.sort("asset"), target)
    return incoming.height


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
