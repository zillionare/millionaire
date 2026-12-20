"""Overlap-based multiplicative rebasing of historical ``adjust`` factors.

When a new provider takes over ``bars:1d``, old rows already stored under the
previous provider's factor basis must be converted before the new provider is
enabled, otherwise a strategy reading across the splice point sees a factor
jump.  The conversion only rewrites ``adjust``; every other field stays as the
stored value.

For each asset with a non-null local factor:

``r(t) = f_new(t) / f_old(t)`` over dates present on both sides, the per-asset
multiplier is ``k_a = median(r(t))``, and the plan is accepted only when
``max |r(t) / k_a - 1| <= tolerance``.  Old rows then become ``f_old(t) * k_a``.
The new provider must publish a daily cumulative multiplicative factor; a
single-event factor series must be accumulated before it can be used here.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, cast

import polars as pl

#: Maximum allowed relative residual after dividing the overlap ratio by the
#: per-asset median multiplier.
REBASE_TOLERANCE = 1e-4


class FactorSwitchError(ValueError):
    """The overlap evidence cannot support a lossless factor rebase."""


@dataclass(frozen=True)
class AssetRebase:
    """One asset's overlap evidence and multiplicative conversion."""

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
    """Per-asset conversion plan plus the overlap window it was built on."""

    assets: tuple[AssetRebase, ...]
    tolerance: float
    overlap_start: str | None = None
    overlap_end: str | None = None
    missing_overlap_assets: tuple[str, ...] = ()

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
            "assets": [item.as_dict() for item in self.assets],
            "rewritten_rows": sum(item.rewritten_rows for item in self.assets),
        }


def _factor_frame(frame: pl.DataFrame | None) -> pl.DataFrame:
    if frame is None or frame.is_empty() or "adjust" not in frame.columns:
        return pl.DataFrame(schema={"date": pl.Date, "asset": pl.Utf8, "adjust": pl.Float64})
    available = [name for name in ("date", "asset", "adjust") if name in frame.columns]
    if not {"date", "asset"} <= set(available):
        return pl.DataFrame(schema={"date": pl.Date, "asset": pl.Utf8, "adjust": pl.Float64})
    frame = frame.select(available).with_columns(
        pl.col("date").cast(pl.Date),
        pl.col("asset").cast(pl.Utf8),
        pl.col("adjust").cast(pl.Float64),
    )
    return frame.drop_nulls(["date", "asset"])


def _overlap_dates(frame: pl.DataFrame) -> tuple[str | None, str | None]:
    dates = frame["date"].drop_nulls()
    if dates.is_empty():
        return None, None
    values = sorted(dates.unique().to_list())
    first, last = values[0], values[-1]
    return (
        first.isoformat() if isinstance(first, dt.date) else str(first)[:10],
        last.isoformat() if isinstance(last, dt.date) else str(last)[:10],
    )


def _new_factor_map(new: pl.DataFrame) -> dict[str, pl.DataFrame]:
    if new.is_empty():
        return {}
    return {
        str(asset): new.filter(pl.col("asset") == asset).drop_nulls("adjust")
        for asset in new["asset"].unique().to_list()
    }


def _asset_rebase(
    asset: str,
    old_rows: pl.DataFrame,
    candidate: pl.DataFrame | None,
    tolerance: float,
) -> AssetRebase | None:
    if (old_rows["adjust"] <= 0).any():
        raise FactorSwitchError(f"{asset} 的本地复权因子存在非正值，无法换算")
    if candidate is None or candidate.is_empty():
        return None
    if (candidate["adjust"] <= 0).any():
        raise FactorSwitchError(f"{asset} 的新 Provider 复权因子存在非正值，无法换算")
    joined = old_rows.select(["date", "adjust"]).join(
        candidate.select(["date", "adjust"]).rename({"adjust": "_new"}),
        on="date",
        how="inner",
    )
    if joined.is_empty():
        return None
    ratios = (joined["_new"].cast(pl.Float64) / joined["adjust"].cast(pl.Float64)).sort()
    median = float(cast(float, ratios.median()))
    residuals = (ratios / median - 1.0).abs()
    max_residual = float(cast(float, residuals.max()))
    if max_residual > tolerance:
        raise FactorSwitchError(
            f"{asset} 的新旧复权因子比例不是常数：重叠 {joined.height} 天，"
            f"乘性常数 {median:.8g}，最大残差 {max_residual:.3e} 超过容差 {tolerance:.1e}；"
            "新 Provider 的 adjust 必须是按日累计的乘性因子（单次事件因子需先累计）"
        )
    first, last = _overlap_dates(joined)
    return AssetRebase(
        asset=asset,
        overlap_days=joined.height,
        multiplier=median,
        max_residual=max_residual,
        rewritten_rows=old_rows.height,
        first_overlap=first,
        last_overlap=last,
        continuity_ok=True,
    )


def build_factor_plan(
    old_daily: pl.DataFrame | None,
    new_daily: pl.DataFrame | None,
    *,
    tolerance: float = REBASE_TOLERANCE,
) -> FactorRebasePlan:
    """Compute the per-asset multiplier and check overlap residuals.

    ``old_daily`` is the stored table; ``new_daily`` is the provider's preview
    frame from the overlap window only (it must not be written anywhere).
    """
    if tolerance <= 0:
        raise ValueError("tolerance must be positive")
    old = _factor_frame(old_daily)
    new = _factor_frame(new_daily)
    overlap_start, overlap_end = _overlap_dates(old)
    if old.is_empty() or old["adjust"].drop_nulls().is_empty():
        return FactorRebasePlan(
            assets=(),
            tolerance=tolerance,
            overlap_start=overlap_start,
            overlap_end=overlap_end,
        )
    new_by_asset = _new_factor_map(new)
    assets: list[AssetRebase] = []
    missing: list[str] = []
    all_old_assets = sorted(
        str(asset)
        for asset in old.filter(pl.col("adjust").is_not_null())["asset"].unique().to_list()
    )
    for asset in all_old_assets:
        old_rows = old.filter((pl.col("asset") == asset) & pl.col("adjust").is_not_null())
        if old_rows.is_empty():
            continue
        rebase = _asset_rebase(asset, old_rows, new_by_asset.get(asset), tolerance)
        if rebase is None:
            missing.append(asset)
        else:
            assets.append(rebase)
    return FactorRebasePlan(
        assets=tuple(assets),
        tolerance=tolerance,
        overlap_start=overlap_start,
        overlap_end=overlap_end,
        missing_overlap_assets=tuple(missing),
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
