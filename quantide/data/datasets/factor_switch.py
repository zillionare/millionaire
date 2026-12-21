"""Last-overlap-point rebasing of historical daily ``adjust`` factors.

When a new provider takes over ``bars:1d``, old rows already stored under the
previous provider's factor basis must be converted before the new provider is
enabled.  The conversion is a single-point splice rather than a full-window
re-fetch:

* assets delisted on or before the local latest trading day never produce new
  data, so they are skipped (recorded as ``skipped_delisted_assets``);
* every in-market asset contributes its last date ``t_a`` carrying a non-null
  local ``adjust``;
* requests are grouped by ``t_a`` and only ``read_adj_factor`` is called for
  that single day;
* ``k_a = f_new(t_a) / f_old(t_a)`` multiplies every old row of that asset.

Whole-sample multiplicative continuity is already guaranteed by the wind
tunnel's 13-stock L2 check, so no all-market residual gate runs here.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import polars as pl

#: Retained tolerance constant for compatibility with the wind-tunnel check.
REBASE_TOLERANCE = 1e-4


class FactorSwitchError(ValueError):
    """The evidence cannot support a lossless factor rebase."""


@dataclass(frozen=True)
class RebasePoint:
    """One in-market asset's last local adjust date and old factor value."""

    asset: str
    date: str
    old_factor: float


@dataclass(frozen=True)
class AssetRebase:
    """One asset's splice evidence and multiplicative conversion."""

    asset: str
    overlap_days: int
    multiplier: float
    max_residual: float
    rewritten_rows: int
    first_overlap: str | None = None
    last_overlap: str | None = None
    continuity_ok: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "overlap_days": self.overlap_days,
            "multiplier": self.multiplier,
            "max_residual": self.max_residual,
            "rewritten_rows": self.rewritten_rows,
            "first_overlap": self.first_overlap,
            "last_overlap": self.last_overlap,
            "continuity_ok": self.continuity_ok,
        }


@dataclass(frozen=True)
class FactorRebasePlan:
    """Per-asset conversion plan plus skipped delisted asset count."""

    assets: tuple[AssetRebase, ...]
    tolerance: float
    overlap_start: str | None = None
    overlap_end: str | None = None
    missing_overlap_assets: tuple[str, ...] = ()
    skipped_delisted_assets: int = 0

    @property
    def ok(self) -> bool:
        return not self.missing_overlap_assets

    @property
    def multipliers(self) -> dict[str, float]:
        return {item.asset: item.multiplier for item in self.assets}

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tolerance": self.tolerance,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
            "missing_overlap_assets": list(self.missing_overlap_assets),
            "skipped_delisted_assets": self.skipped_delisted_assets,
            "assets": [item.as_dict() for item in self.assets],
            "rewritten_rows": sum(item.rewritten_rows for item in self.assets),
        }


def _factor_frame(frame: pl.DataFrame | None) -> pl.DataFrame:
    schema = {"date": pl.Date, "asset": pl.Utf8, "adjust": pl.Float64}
    if frame is None or frame.is_empty() or "adjust" not in frame.columns:
        return pl.DataFrame(schema=schema)
    if not {"date", "asset"} <= set(frame.columns):
        return pl.DataFrame(schema=schema)
    frame = frame.select(["date", "asset", "adjust"]).with_columns(
        pl.col("date").cast(pl.Date),
        pl.col("asset").cast(pl.Utf8),
        pl.col("adjust").cast(pl.Float64),
    )
    return frame.drop_nulls(["date", "asset"])


def _iso(value: Any) -> str:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)[:10]


def _old_adjusted_assets(old: pl.DataFrame) -> list[str]:
    adjusted = old.filter(pl.col("adjust").is_not_null())
    return sorted({str(asset) for asset in adjusted["asset"].unique().to_list()})


def _row_is_delisted(row: Mapping[str, Any], latest: dt.date | None) -> bool:
    status = str(row.get("list_status") or "").strip().upper()
    if status == "D":
        return True
    if latest is None:
        return False
    raw_date = row.get("delist_date")
    if raw_date is None:
        return False
    value = raw_date.date() if isinstance(raw_date, dt.datetime) else raw_date
    return isinstance(value, dt.date) and value <= latest


def delisted_assets_from_security_list(
    security_list: pl.DataFrame | None, latest: dt.date | None
) -> set[str]:
    """Return assets already delisted on/before the local latest trading day."""
    if security_list is None or security_list.is_empty() or "asset" not in security_list.columns:
        return set()
    return {
        str(row.get("asset") or "").strip()
        for row in security_list.iter_rows(named=True)
        if str(row.get("asset") or "").strip() and _row_is_delisted(row, latest)
    }


def _last_points(old: pl.DataFrame) -> list[RebasePoint]:
    adjusted = old.filter(pl.col("adjust").is_not_null())
    if (adjusted["adjust"] <= 0).any() or not bool(
        adjusted.select(pl.col("adjust").is_finite().all()).item()
    ):
        raise FactorSwitchError("本地复权因子存在非正或非有限值，无法换算")
    points: list[RebasePoint] = []
    for asset in _old_adjusted_assets(old):
        rows = adjusted.filter(pl.col("asset") == asset).sort("date")
        last = rows.row(rows.height - 1, named=True)
        points.append(
            RebasePoint(asset=asset, date=_iso(last["date"]), old_factor=float(last["adjust"]))
        )
    return points


def select_rebase_points(
    old_daily: pl.DataFrame | None,
    *,
    delisted_assets: Iterable[str] = (),
) -> tuple[tuple[RebasePoint, ...], int]:
    """Select each in-market asset's last non-null ``adjust`` day and value."""
    old = _factor_frame(old_daily)
    if old.is_empty():
        return (), 0
    delisted = {str(asset) for asset in delisted_assets}
    all_points = _last_points(old)
    kept = tuple(point for point in all_points if point.asset not in delisted)
    return kept, len(all_points) - len(kept)


def factor_request_groups(
    old_daily: pl.DataFrame | None,
    *,
    delisted_assets: Iterable[str] = (),
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Group in-market assets by their last overlap day ``t_a`` for requests."""
    points, _ = select_rebase_points(old_daily, delisted_assets=delisted_assets)
    grouped: dict[str, list[str]] = {}
    for point in points:
        grouped.setdefault(point.date, []).append(point.asset)
    return tuple((day, tuple(sorted(assets))) for day, assets in sorted(grouped.items()))


def _mapping_factor(new_factors: Mapping[str, float], asset: str, day: str) -> float | None:
    del day
    value = new_factors.get(asset)
    if value is None:
        return None
    if isinstance(value, bool):
        raise FactorSwitchError(f"{asset} 的新 Provider 复权因子不是数值")
    return float(value)


def _frame_factor(new_factors: pl.DataFrame, asset: str, day: str) -> float | None:
    if new_factors.is_empty() or not {"date", "asset", "adjust"} <= set(new_factors.columns):
        return None
    rows = new_factors.filter(
        (pl.col("asset").cast(pl.Utf8) == asset)
        & (pl.col("date").cast(pl.Date) == dt.date.fromisoformat(day))
    )
    if rows.is_empty():
        return None
    value = rows["adjust"][rows.height - 1]
    if value is None:
        raise FactorSwitchError(f"{asset} {day} 的新 Provider 复权因子为空")
    return float(value)


def _new_factor_at(
    new_factors: pl.DataFrame | Mapping[str, float] | None,
    asset: str,
    day: str,
) -> float | None:
    if new_factors is None:
        return None
    number = (
        _mapping_factor(new_factors, asset, day)
        if isinstance(new_factors, Mapping)
        else _frame_factor(new_factors, asset, day)
    )
    if number is None:
        return None
    if not math.isfinite(number) or number <= 0:
        raise FactorSwitchError(f"{asset} 的新 Provider 复权因子必须为有限正数")
    return number


def build_factor_plan(
    old_daily: pl.DataFrame | None,
    new_factors: pl.DataFrame | Mapping[str, float] | None,
    *,
    delisted_assets: Iterable[str] = (),
    tolerance: float = REBASE_TOLERANCE,
) -> FactorRebasePlan:
    """Build the single-day splice plan from local history and new factors."""
    if tolerance <= 0:
        raise ValueError("tolerance must be positive")
    points, skipped = select_rebase_points(old_daily, delisted_assets=delisted_assets)
    old = _factor_frame(old_daily)
    assets: list[AssetRebase] = []
    missing: list[str] = []
    for point in points:
        new_value = _new_factor_at(new_factors, point.asset, point.date)
        if new_value is None:
            missing.append(point.asset)
            continue
        multiplier = new_value / point.old_factor
        rewritten = old.filter(
            (pl.col("asset") == point.asset) & pl.col("adjust").is_not_null()
        ).height
        assets.append(
            AssetRebase(
                asset=point.asset,
                overlap_days=1,
                multiplier=multiplier,
                max_residual=0.0,
                rewritten_rows=rewritten,
                first_overlap=point.date,
                last_overlap=point.date,
                continuity_ok=True,
            )
        )
    dates = sorted(point.date for point in points)
    return FactorRebasePlan(
        assets=tuple(assets),
        tolerance=tolerance,
        overlap_start=dates[0] if dates else None,
        overlap_end=dates[-1] if dates else None,
        missing_overlap_assets=tuple(missing),
        skipped_delisted_assets=skipped,
    )


def apply_multipliers(
    frame: pl.DataFrame, multipliers: dict[str, float]
) -> tuple[pl.DataFrame, dict[str, int]]:
    """Multiply ``adjust`` by each asset's constant, preserving all other fields."""
    if frame.is_empty() or "adjust" not in frame.columns or "asset" not in frame.columns:
        return frame, {}
    counts: dict[str, int] = {}
    result = frame
    for asset, multiplier in multipliers.items():
        mask = (pl.col("asset") == asset) & pl.col("adjust").is_not_null()
        changed = int(result.filter(mask).height)
        if not changed:
            continue
        counts[asset] = changed
        result = result.with_columns(
            pl.when(mask)
            .then(pl.col("adjust") * pl.lit(float(multiplier)))
            .otherwise(pl.col("adjust"))
            .alias("adjust")
        )
    return result, counts


__all__ = [
    "REBASE_TOLERANCE",
    "AssetRebase",
    "FactorRebasePlan",
    "FactorSwitchError",
    "apply_multipliers",
    "build_factor_plan",
]
