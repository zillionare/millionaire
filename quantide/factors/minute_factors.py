"""Built-in 30-minute factors for the intraday strategy family.

Five factors from the v0.5-003 interface contract (interfaces §10).  They are
plain functions over closed 30-minute bars so the strategy, the factor wind
tunnel and the golden-case tests all compute the same numbers:

* every factor is grouped by ``asset`` — one security never reads another;
* only bars at or before the current row are used (no future bar);
* a missing input yields ``null`` rather than a guessed value (missing-data
  semantics of v0.5-002), so a model can tell "unknown" from "zero".

Timestamps are naive exchange-local bar-close times; a session is one calendar
date and its first bar is the day's open anchor.
"""

from __future__ import annotations

from collections.abc import Iterable

import polars as pl

#: IDs in the order the strategy declares them.
MINUTE_FACTOR_IDS: tuple[str, ...] = (
    "m30_open_return",
    "m30_vwap_dev",
    "m30_volume_ratio",
    "m30_realized_vol",
    "m30_limit_distance",
)
#: Default lookback for ``m30_volume_ratio`` (bars before the current one).
VOLUME_RATIO_WINDOW = 8
#: Minimum closed bars before ``m30_realized_vol`` is defined.
REALIZED_VOL_WARMUP = 1


def _sorted(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.sort(["asset", "date"])


def m30_open_return(frame: pl.DataFrame) -> pl.Series:
    """``close / first_open_of_day - 1``: the move since the session opened."""
    first_open = pl.col("open").first().over(["asset", pl.col("date").dt.date()])
    return (
        _sorted(frame)
        .select((pl.col("close").cast(pl.Float64) / first_open.cast(pl.Float64) - 1.0).alias("v"))
        .to_series()
    )


def m30_vwap_dev(frame: pl.DataFrame) -> pl.Series:
    """``close / cumulative_vwap - 1``; null while the session has no volume."""
    ordered = _sorted(frame)
    session = [pl.col("asset"), pl.col("date").dt.date()]
    cum_amount = pl.col("amount").cast(pl.Float64).cum_sum().over(session)
    cum_volume = pl.col("volume").cast(pl.Float64).cum_sum().over(session)
    vwap = pl.when(cum_volume > 0).then(cum_amount / cum_volume).otherwise(None)
    return ordered.select(
        pl.when(vwap.is_not_null() & (vwap != 0))
        .then(pl.col("close").cast(pl.Float64) / vwap - 1.0)
        .otherwise(None)
        .alias("v")
    ).to_series()


def m30_volume_ratio(frame: pl.DataFrame, window: int = VOLUME_RATIO_WINDOW) -> pl.Series:
    """``volume / mean(previous N volumes)``; null during warmup or on zero base."""
    ordered = _sorted(frame)
    volume = pl.col("volume").cast(pl.Float64)
    baseline = volume.shift(1).rolling_mean(window_size=window, min_samples=window).over("asset")
    return ordered.select(
        pl.when(baseline.is_not_null() & (baseline > 0))
        .then(volume / baseline)
        .otherwise(None)
        .alias("v")
    ).to_series()


def m30_realized_vol(frame: pl.DataFrame) -> pl.Series:
    """Sample standard deviation of the session's closed log returns so far."""
    ordered = _sorted(frame)
    session = [pl.col("asset"), pl.col("date").dt.date()]
    log_return = (
        pl.col("close").cast(pl.Float64) / pl.col("close").shift(1).cast(pl.Float64)
    ).log()
    computed = ordered.with_columns(log_return.alias("_r")).with_columns(
        pl.when(pl.int_range(pl.len()).over(session) >= REALIZED_VOL_WARMUP)
        .then(pl.col("_r"))
        .otherwise(None)
        .alias("_r")
    )
    rolling = pl.col("_r").rolling_std(window_size=len(ordered), min_samples=2).over(session)
    return computed.select(
        pl.when(pl.col("_r").is_not_null().cum_sum().over(session) >= 2)
        .then(rolling)
        .otherwise(None)
        .alias("v")
    ).to_series()


def m30_limit_distance(frame: pl.DataFrame) -> pl.Series:
    """``(up_limit - close) / close``; null when the limit price is unknown."""
    ordered = _sorted(frame)
    if "up_limit" not in ordered.columns:
        return pl.Series("v", [None] * ordered.height, dtype=pl.Float64)
    limit = pl.col("up_limit").cast(pl.Float64)
    return ordered.select(
        pl.when(limit.is_not_null() & (limit > 0))
        .then((limit - pl.col("close").cast(pl.Float64)) / pl.col("close").cast(pl.Float64))
        .otherwise(None)
        .alias("v")
    ).to_series()


_COMPUTERS = {
    "m30_open_return": m30_open_return,
    "m30_vwap_dev": m30_vwap_dev,
    "m30_volume_ratio": m30_volume_ratio,
    "m30_realized_vol": m30_realized_vol,
    "m30_limit_distance": m30_limit_distance,
}


def compute_minute_features(
    frame: pl.DataFrame, factor_ids: Iterable[str] = MINUTE_FACTOR_IDS
) -> pl.DataFrame:
    """Return ``(date, asset, <factor>)`` for the requested built-in factors."""
    ordered = _sorted(frame).select(
        [
            "date",
            "asset",
            *(
                name
                for name in ("open", "close", "volume", "amount", "up_limit")
                if name in frame.columns
            ),
        ]
    )
    exprs = []
    for factor_id in factor_ids:
        computer = _COMPUTERS.get(factor_id)
        if computer is None:
            raise ValueError(f"未知的 30 分钟内置因子：{factor_id}")
        exprs.append(computer(ordered).alias(factor_id))
    return ordered.select(["date", "asset", *exprs])


__all__ = [
    "MINUTE_FACTOR_IDS",
    "REALIZED_VOL_WARMUP",
    "VOLUME_RATIO_WINDOW",
    "compute_minute_features",
    "m30_limit_distance",
    "m30_open_return",
    "m30_realized_vol",
    "m30_vwap_dev",
    "m30_volume_ratio",
]
