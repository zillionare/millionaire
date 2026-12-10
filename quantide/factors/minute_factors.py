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

import hashlib
from collections.abc import Callable, Iterable
from pathlib import Path

import polars as pl

from quantide.factors.plugins import FactorPlugin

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
#: Price scale from the canonical bar storage contract: ``amount`` is stored in
#: thousand CNY (1000 元) and ``volume`` in hands (手 = 100 shares), so
#: ``amount / volume`` is 1/10 of the traded price in CNY.
#: Real VWAP = ``cum_amount * 1000 / (cum_volume * 100)`` = ``cum_amount * 10 / cum_volume``.
MINUTE_VWAP_PRICE_SCALE = 10.0
#: Group name shared with the factor catalog.
MINUTE_FACTOR_GROUP = "30分钟内置"
#: Display name, formula and data requirement for each built-in factor.
MINUTE_FACTOR_META: dict[str, tuple[str, str, str]] = {
    "m30_open_return": ("30 分钟开盘收益", "close / 当日首根 open − 1", "当日已闭合 bar"),
    "m30_vwap_dev": (
        "30 分钟 VWAP 偏离",
        "close / 当日累计 VWAP − 1（amount 千元、volume 手，VWAP = cum_amount × 10 / cum_volume）",
        "当日已闭合 bar",
    ),
    "m30_volume_ratio": ("30 分钟量比", "本根 volume / 近 N 根均值", "近 N 根已闭合 bar"),
    "m30_realized_vol": ("30 分钟已实现波动", "当日已闭合 bar 对数收益标准差", "当日已闭合 bar"),
    "m30_limit_distance": ("30 分钟涨停距离", "(up_limit − close) / close", "up_limit"),
}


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
    """``close / cumulative_vwap - 1``; null while the session has no volume.

    Inputs follow the canonical bar storage contract: ``amount`` is thousand
    CNY (千元) and ``volume`` is hands (手, 100 shares each).  The session VWAP
    in CNY is therefore ``cum_amount * MINUTE_VWAP_PRICE_SCALE / cum_volume``;
    dividing the stored units directly would report roughly ``10 * close /
    VWAP - 1`` instead of a deviation around zero.
    """
    ordered = _sorted(frame)
    session = [pl.col("asset"), pl.col("date").dt.date()]
    cum_amount = pl.col("amount").cast(pl.Float64).cum_sum().over(session)
    cum_volume = pl.col("volume").cast(pl.Float64).cum_sum().over(session)
    vwap = (
        pl.when(cum_volume > 0)
        .then(cum_amount * MINUTE_VWAP_PRICE_SCALE / cum_volume)
        .otherwise(None)
    )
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


_COMPUTERS: dict[str, Callable[[pl.DataFrame], pl.Series]] = {
    "m30_open_return": m30_open_return,
    "m30_vwap_dev": m30_vwap_dev,
    "m30_volume_ratio": m30_volume_ratio,
    "m30_realized_vol": m30_realized_vol,
    "m30_limit_distance": m30_limit_distance,
}

#: Columns each built-in factor reads.  ``m30_limit_distance`` needs the
#: authoritative limit price; the other four only need OHLCV inputs.
_PLUGIN_COLUMNS: dict[str, tuple[str, ...]] = {
    "m30_open_return": ("open", "close"),
    "m30_vwap_dev": ("close", "volume", "amount"),
    "m30_volume_ratio": ("volume",),
    "m30_realized_vol": ("close",),
    "m30_limit_distance": ("close", "up_limit"),
}
#: Bars that are always null before the factor is defined, per asset.
_PLUGIN_WARMUP: dict[str, int] = {
    "m30_open_return": 0,
    "m30_vwap_dev": 0,
    "m30_volume_ratio": VOLUME_RATIO_WINDOW,
    "m30_realized_vol": 2,
    "m30_limit_distance": 0,
}
_MODULE_FINGERPRINT = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]


def minute_factor_source_hash(factor_id: str) -> str:
    """Return a deterministic fingerprint tied to this module's source bytes."""
    return hashlib.sha256(f"{_MODULE_FINGERPRINT}:{factor_id}".encode()).hexdigest()[:16]


def _plugin_compute(
    computer: Callable[[pl.DataFrame], pl.Series],
) -> Callable[[pl.DataFrame], pl.Series]:
    """Adapt a 30m plugin frame (keyed by ``dt``) to the built-in bar frame."""

    def compute(frame: pl.DataFrame) -> pl.Series:
        data = frame
        if "date" not in data.columns and "dt" in data.columns:
            data = data.with_columns(pl.col("dt").alias("date"))
        return computer(data)

    return compute


def _plugin_declarations() -> tuple[FactorPlugin, ...]:
    declarations = []
    for factor_id in MINUTE_FACTOR_IDS:
        display, formula, _requirements = MINUTE_FACTOR_META[factor_id]
        declarations.append(
            FactorPlugin(
                factor_id=factor_id,
                display_name=display,
                compute=_plugin_compute(_COMPUTERS[factor_id]),
                group=MINUTE_FACTOR_GROUP,
                bar_interval="30m",
                price_adjustment="raw",
                required_columns=_PLUGIN_COLUMNS[factor_id],
                warmup_bars=_PLUGIN_WARMUP[factor_id],
                direction="positive",
                principle=display,
                formula=formula,
                caveats="up_limit 缺失时为 null" if factor_id == "m30_limit_distance" else "",
                source_hash=minute_factor_source_hash(factor_id),
                builtin=True,
            )
        )
    return tuple(declarations)


#: Built-in 30m factors exposed through the ``FactorPlugin`` contract.
MINUTE_FACTOR_PLUGINS: tuple[FactorPlugin, ...] = _plugin_declarations()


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
    "MINUTE_FACTOR_GROUP",
    "MINUTE_FACTOR_IDS",
    "MINUTE_FACTOR_META",
    "MINUTE_FACTOR_PLUGINS",
    "REALIZED_VOL_WARMUP",
    "VOLUME_RATIO_WINDOW",
    "compute_minute_features",
    "m30_limit_distance",
    "m30_open_return",
    "m30_realized_vol",
    "m30_vwap_dev",
    "m30_volume_ratio",
    "minute_factor_source_hash",
]
