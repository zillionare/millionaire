"""Cross-sectional 30-minute ML decision path.

The 30-minute strategy is a complete strategy: at every closed slot it scores
the pool, ranks the names and holds the top ``k``.  This module owns the parts
that must be identical between training and inference:

* the **panel** — built-in 30m factors plus the previous day's daily factors,
  aligned so that a daily value computed at the close of ``d`` first appears on
  ``d+1``'s first bar (never on ``d`` itself);
* the **label** — the T+1-realizable forward return from
  :mod:`quantide.strategies.example._ml_intraday_labels`;
* the **model** — a single-threaded, fixed-seed LightGBM ranker (``D-22``);
* the **purge** — training only on labels whose exit bar has already closed at
  the decision instant.

Everything here is pure so the golden tests can recompute it by hand.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import polars as pl

from quantide.factors.alpha import standardize_features
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS, compute_minute_features
from quantide.factors.registry import compute_feature_panel
from quantide.strategies.example._ml_intraday_labels import (
    ReturnLabelSpec,
    compute_minute_labels,
    purge_mask,
)

#: Daily factors reused at 30m; computed at a close, visible from the next bar.
DEFAULT_DAILY_FEATURES: tuple[str, ...] = (
    "rev_5d_shrink_vol",
    "ma20_slope",
    "intraday_ret",
    "overnight_gap",
    "vol_ratio_5_20",
)
#: Label contract for every 30m sample (interfaces §2).
MINUTE_LABEL_SPEC = ReturnLabelSpec()
#: LightGBM determinism settings (``D-22``): one thread, fixed seed, row-wise.
LIGHTGBM_PARAMS: dict[str, Any] = {
    "n_estimators": 60,
    "max_depth": 4,
    "num_leaves": 15,
    "learning_rate": 0.05,
    "subsample_for_bin": 5000,
    "verbosity": -1,
    "n_jobs": 1,
    "deterministic": True,
    "force_row_wise": True,
    "random_state": 42,
}
MIN_TRAINING_ROWS = 30


class InsufficientMinuteTrainingData(RuntimeError):
    """There are not enough matured, labelled rows to fit a model."""


def _requested_cross_interval_columns(
    frame_columns: set[str], feature_ids: Sequence[str]
) -> list[str]:
    candidates: list[str] = []
    for name in feature_ids:
        raw = name[:-2] if name.endswith("_z") else name
        if not raw.endswith("_d1"):
            continue
        for col in (raw, f"{raw}_z"):
            if col in frame_columns:
                candidates.append(col)
    return list(dict.fromkeys(candidates))


def _cross_interval_columns(
    frame: pl.DataFrame, feature_ids: Sequence[str] | None = None
) -> list[str]:
    """Collect the cross-interval (``*_d1`` / ``*_d1_z``) columns to validate."""
    if feature_ids is not None:
        return _requested_cross_interval_columns(set(frame.columns), feature_ids)
    raw_cols = [col for col in frame.columns if col.endswith("_d1")]
    return raw_cols or [col for col in frame.columns if col.endswith("_d1_z")]


def _filter_valid_cross_interval(
    frame: pl.DataFrame, feature_ids: Sequence[str] | None = None
) -> pl.DataFrame:
    """Exclude rows where any cross-interval factor is null, NaN or non-finite (D-39)."""
    cols = _cross_interval_columns(frame, feature_ids)
    if not cols or frame.is_empty():
        return frame
    mask = pl.all_horizontal(
        *(pl.col(col).is_not_null() & pl.col(col).cast(pl.Float64).is_finite() for col in cols)
    )
    return frame.filter(mask)


@dataclass
class MinuteRankModel:
    """A fitted LightGBM regressor plus the provenance a verdict depends on."""

    feature_ids: tuple[str, ...] = ()
    fitted_rows: int = 0
    train_start: str = ""
    train_end: str = ""
    label_spec: dict[str, str] = field(default_factory=lambda: MINUTE_LABEL_SPEC.as_dict())
    _model: Any = None

    @property
    def ready(self) -> bool:
        return self._model is not None

    def fit(self, panel: pl.DataFrame, label_col: str = "label") -> MinuteRankModel:
        """Fit on matured rows only; cross-interval nulls are excluded (D-39)."""
        selected = tuple(self.feature_ids or feature_columns())
        usable = panel.filter(pl.col(label_col).is_not_null() & pl.col(label_col).is_finite())
        usable = _filter_valid_cross_interval(usable, selected)
        if usable.height < MIN_TRAINING_ROWS:
            raise InsufficientMinuteTrainingData(
                f"30 分钟训练样本不足：{usable.height} < {MIN_TRAINING_ROWS}"
            )
        import lightgbm as lgb

        features = tuple(name if name.endswith("_z") else f"{name}_z" for name in selected)
        x = usable.select(features).fill_null(0.0).fill_nan(0.0).to_numpy().astype(np.float64)
        y = usable[label_col].to_numpy().astype(np.float64)
        model = lgb.LGBMRegressor(**LIGHTGBM_PARAMS)
        model.fit(x, y)
        self._model = model
        self.feature_ids = tuple(features)
        self.fitted_rows = usable.height
        dates = usable["date"].to_list()
        self.train_start = str(min(dates))
        self.train_end = str(max(dates))
        return self

    def score(self, cross_section: pl.DataFrame) -> list[float]:
        """Predict one slot's cross-section in the fitted feature order."""
        if self._model is None:
            raise InsufficientMinuteTrainingData("模型尚未训练")
        if cross_section.is_empty():
            return []
        x = (
            cross_section.select(self.feature_ids)
            .fill_null(0.0)
            .fill_nan(0.0)
            .to_numpy()
            .astype(np.float64)
        )
        return [float(value) for value in self._model.predict(x)]


def daily_feature_frame(
    daily: pl.DataFrame,
    daily_features: Sequence[str] = DEFAULT_DAILY_FEATURES,
) -> pl.DataFrame:
    """Compute the requested daily cross-interval factors (builtins + 1d plugins)."""
    cols = tuple(dict.fromkeys(daily_features))
    if daily.is_empty() or not cols:
        return (
            pl.DataFrame({"date": [], "asset": []})
            if daily.is_empty()
            else daily.select(["date", "asset"])
        )
    computed = compute_feature_panel(
        daily.sort(["date", "asset"]),
        feature_cols=cols,
        stock_meta=None,
        strict_plugins=True,
        interval="1d",
    )
    missing = [name for name in cols if name not in computed.columns]
    if missing:
        raise ValueError(f"未知或未计算的日线因子：{', '.join(missing)}")
    return computed.select(["date", "asset", *cols])


def daily_source_day(
    slot_time: dt.datetime,
    *,
    execution_mode: str = "next_open",
    calendar: Any = None,
) -> dt.date:
    """Return the session whose daily factors a 30m slot may read (D-39).

    30m slots (including 15:00) always read the **previous trading day** by the
    exchange calendar (never the data frame), so a daily value computed at the
    close of ``d`` first appears on ``d+1``.  Training and inference call this
    same function, so the panel is built by one rule.
    """
    from quantide.service.bar_access import previous_session

    del execution_mode
    day = slot_time.date() if isinstance(slot_time, dt.datetime) else slot_time
    if calendar is None:
        from quantide.data.models.calendar import calendar as exchange_calendar

        calendar = exchange_calendar
    return previous_session(calendar, day)


def align_daily_to_slots(
    slots: pl.DataFrame,
    daily_features: pl.DataFrame,
    *,
    feature_names: Sequence[str] | None = None,
    execution_mode: str = "next_open",
    calendar: Any = None,
) -> pl.DataFrame:
    """Attach each slot's daily factors from its causal source day (D-39).

    The source day is decided by :func:`daily_source_day` — always the previous
    trading day from the exchange calendar, so the alignment is identical
    whether or not the day's own daily bar happens to be in the frame (the
    backtest/simulation divergence D-39 fixes).
    """
    cols = (
        tuple(dict.fromkeys(feature_names))
        if feature_names is not None
        else tuple(c for c in daily_features.columns if c not in {"date", "asset"})
    )
    if not cols or daily_features.is_empty() or slots.is_empty():
        return slots
    slot_dates = slots["date"].unique(maintain_order=True)
    mapping = pl.DataFrame(
        {
            "date": slot_dates,
            "_source_day": [
                daily_source_day(value, execution_mode=execution_mode, calendar=calendar)
                for value in slot_dates.to_list()
            ],
        },
        schema={"date": slots.schema["date"], "_source_day": pl.Date},
    )
    renamed = daily_features.select(["date", "asset", *cols]).rename(
        {"date": "_source_day", **{name: f"{name}_d1" for name in cols}}
    )
    aligned = (
        slots.with_row_index("_row")
        .join(mapping, on="date", how="left")
        .join(renamed, on=["_source_day", "asset"], how="left")
        .sort("_row")
    )
    return aligned.drop(["_row", "_source_day"])


def _compute_minute_feature_frame(
    minute_bars: pl.DataFrame,
    feature_ids: Sequence[str],
    *,
    adjusted_minutes: bool = False,
) -> pl.DataFrame:
    """Compute built-in 30m factors and 30m external factor plugins."""
    ordered_ids = tuple(dict.fromkeys(feature_ids))
    builtin_set = frozenset(MINUTE_FACTOR_IDS)
    builtin = tuple(name for name in ordered_ids if name in builtin_set)
    external = tuple(name for name in ordered_ids if name not in builtin_set)
    features = compute_minute_features(minute_bars, builtin)
    if not external:
        return features
    # ``load_pool_bars`` returns QFQ-adjusted 30m prices along with ``adjust``;
    # strip ``adjust`` so hfq plugins do not scale already-adjusted bars twice.
    plugin_input = (
        minute_bars.drop("adjust")
        if adjusted_minutes and "adjust" in minute_bars.columns
        else minute_bars
    )
    plugin_input = plugin_input.with_columns(pl.col("date").cast(pl.Datetime("ms")).alias("dt"))
    plugin_panel = compute_feature_panel(
        plugin_input,
        feature_cols=external,
        strict_plugins=True,
        interval="30m",
    )
    missing = [name for name in external if name not in plugin_panel.columns]
    if missing:
        raise ValueError(f"未知的 30 分钟因子：{', '.join(missing)}")
    joined = (
        plugin_panel.select(["asset", "dt", *external])
        .rename({"dt": "date"})
        .with_columns(pl.col("date").cast(features.schema["date"]))
    )
    return features.join(joined, on=["date", "asset"], how="left").select(
        ["date", "asset", *ordered_ids]
    )


def build_minute_panel(
    minute_bars: pl.DataFrame,
    daily_bars: pl.DataFrame,
    *,
    feature_ids: tuple[str, ...] = MINUTE_FACTOR_IDS,
    daily_features: tuple[str, ...] = DEFAULT_DAILY_FEATURES,
    execution_mode: str = "next_open",
    calendar: Any = None,
    adjusted_minutes: bool = False,
) -> pl.DataFrame:
    """Assemble ``date, asset, <factors>, <daily factors>, label``.

    The panel is the single input both training and inference read, so a
    mismatch between them is impossible by construction.  ``execution_mode`` and
    ``calendar`` decide the cross-interval source day (D-39), identically for
    training and inference.
    """
    if minute_bars.is_empty():
        return pl.DataFrame({"date": [], "asset": []})
    features = _compute_minute_feature_frame(
        minute_bars, feature_ids, adjusted_minutes=adjusted_minutes
    )
    labelled = compute_minute_labels(minute_bars)
    if "exit_date" not in labelled.columns:
        labelled = labelled.with_columns(pl.lit(None, dtype=pl.Datetime("us")).alias("exit_date"))
    columns = ["date", "asset", "exit_date", "label"] + [
        name for name in ("entry_date",) if name in labelled.columns
    ]
    labels = labelled.select(columns).with_columns(pl.col("date").cast(features.schema["date"]))
    panel = features.join(labels, on=["date", "asset"], how="left")
    if daily_features:
        if daily_bars is not None and not daily_bars.is_empty():
            aligned = align_daily_to_slots(
                panel.select(["date", "asset"]),
                daily_feature_frame(daily_bars, daily_features),
                feature_names=daily_features,
                execution_mode=execution_mode,
                calendar=calendar,
            )
            panel = panel.join(aligned, on=["date", "asset"], how="left")
        else:
            panel = panel.with_columns(
                pl.lit(None, dtype=pl.Float64).alias(f"{name}_d1") for name in daily_features
            )
    return panel.sort(["date", "asset"])


def cross_interval_missing(panel: pl.DataFrame, daily_features: tuple[str, ...]) -> bool:
    """Whether a slot's cross-interval factors are entirely null (D-39).

    A slot whose daily ``*_d1`` columns are all null for every candidate is a
    data gap, not a zero: scoring it with ``fill_null(0.0)`` would silently
    train and predict on different feature distributions.  Returns ``True`` when
    every cross-interval column is null across the whole frame passed in.
    """
    if panel.is_empty() or not daily_features:
        return False
    columns = [f"{name}_d1" for name in daily_features if f"{name}_d1" in panel.columns]
    if not columns:
        return False
    return all(panel[column].null_count() == panel.height for column in columns)


def feature_columns(
    feature_ids: tuple[str, ...] = MINUTE_FACTOR_IDS,
    daily_features: tuple[str, ...] = DEFAULT_DAILY_FEATURES,
) -> tuple[str, ...]:
    """Every raw feature column, in the order the model expects."""
    return (*feature_ids, *(f"{name}_d1" for name in daily_features))


def standardize_panel(
    panel: pl.DataFrame,
    *,
    feature_ids: tuple[str, ...] = MINUTE_FACTOR_IDS,
    daily_features: tuple[str, ...] = DEFAULT_DAILY_FEATURES,
) -> pl.DataFrame:
    """Add the ``*_z`` columns both training and inference read.

    Standardisation is cross-sectional per slot, so a slot's score never
    depends on how many bars came before it — only on the candidates in it.
    """
    if panel.is_empty():
        return panel
    raw_columns = feature_columns(feature_ids, daily_features)
    if not raw_columns:
        return panel
    return standardize_features(panel, list(raw_columns))


def training_rows(
    standardized: pl.DataFrame,
    decision_time: dt.datetime,
    *,
    train_window_bars: int = 480,
    feature_ids: tuple[str, ...] | None = None,
) -> pl.DataFrame:
    """Return the labelled rows a model may train on at ``decision_time``.

    Purge runs before the window is cut, so a label whose exit bar closes after
    the decision instant can never enter training even if it is the most recent
    row in the frame.  Cross-interval rows with null/NaN values are excluded
    (D-39).
    """
    if standardized.is_empty() or "label" not in standardized.columns:
        return standardized.head(0)
    matured = standardized.filter(purge_mask(standardized, decision_time))
    if matured.is_empty():
        return matured
    matured = _filter_valid_cross_interval(matured, feature_ids)
    if matured.is_empty():
        return matured
    return matured.sort("date").tail(max(1, train_window_bars))


def rank_slot(
    model: MinuteRankModel, panel: pl.DataFrame, slot: dt.datetime
) -> list[dict[str, Any]]:
    """Score and sort one closed slot's candidates, best first."""
    slot = slot.replace(tzinfo=None) if slot.tzinfo is not None else slot
    cross = panel.filter(pl.col("date").cast(pl.Datetime("ms")) == slot)
    if cross.is_empty():
        return []
    scores = model.score(cross)
    rows: list[dict[str, Any]] = [
        {"asset": str(row["asset"]), "score": score, "close": row.get("close")}
        for row, score in zip(cross.iter_rows(named=True), scores, strict=True)
    ]
    rows.sort(key=lambda item: (-float(item["score"]), str(item["asset"])))
    return [{"rank": index + 1, **item} for index, item in enumerate(rows)]


__all__ = [
    "DEFAULT_DAILY_FEATURES",
    "InsufficientMinuteTrainingData",
    "LIGHTGBM_PARAMS",
    "MINUTE_LABEL_SPEC",
    "MinuteRankModel",
    "align_daily_to_slots",
    "build_minute_panel",
    "cross_interval_missing",
    "daily_feature_frame",
    "daily_source_day",
    "feature_columns",
    "rank_slot",
    "standardize_panel",
    "training_rows",
]
