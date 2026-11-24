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
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import polars as pl

from quantide.factors.alpha import compute_alpha_features, standardize_features
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS, compute_minute_features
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
        """Fit on matured rows only; the caller has already purged the panel."""
        usable = panel.filter(pl.col(label_col).is_not_null() & pl.col(label_col).is_finite())
        if usable.height < MIN_TRAINING_ROWS:
            raise InsufficientMinuteTrainingData(
                f"30 分钟训练样本不足：{usable.height} < {MIN_TRAINING_ROWS}"
            )
        import lightgbm as lgb

        features = tuple(
            name if name.endswith("_z") else f"{name}_z"
            for name in (self.feature_ids or feature_columns())
        )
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


def daily_feature_frame(daily: pl.DataFrame) -> pl.DataFrame:
    """Compute the daily cross-interval factors from closed daily bars."""
    if daily.is_empty():
        return pl.DataFrame({"date": [], "asset": []})
    return compute_alpha_features(daily.sort(["date", "asset"]), stock_meta=None).select(
        ["date", "asset", *DEFAULT_DAILY_FEATURES]
    )


def align_daily_to_slots(slots: pl.DataFrame, daily_features: pl.DataFrame) -> pl.DataFrame:
    """Attach each session's daily factors from the *previous* trading day.

    The rule is the contract (interfaces §3): a daily value computed at the
    close of ``d`` first becomes usable on ``d+1``.  Joining on the previous
    session — never the same day — is what keeps the alignment causal.
    """
    if daily_features.is_empty() or slots.is_empty():
        return slots
    sessions = sorted(set(daily_features["date"].to_list()))
    previous = {day: sessions[index - 1] for index, day in enumerate(sessions) if index}
    slot_dates = slots["date"].unique(maintain_order=True)
    mapping = pl.DataFrame(
        {
            "date": slot_dates,
            "_source_day": [previous.get(value.date()) for value in slot_dates.to_list()],
        },
        schema={"date": slots.schema["date"], "_source_day": pl.Date},
    )
    renamed = daily_features.rename({"date": "_source_day"}).rename(
        {name: f"{name}_d1" for name in DEFAULT_DAILY_FEATURES}
    )
    aligned = (
        slots.with_row_index("_row")
        .join(mapping, on="date", how="left")
        .join(renamed, on=["_source_day", "asset"], how="left")
        .sort("_row")
    )
    return aligned.drop(["_row", "_source_day"])


def build_minute_panel(
    minute_bars: pl.DataFrame,
    daily_bars: pl.DataFrame,
    *,
    feature_ids: tuple[str, ...] = MINUTE_FACTOR_IDS,
    daily_features: tuple[str, ...] = DEFAULT_DAILY_FEATURES,
) -> pl.DataFrame:
    """Assemble ``date, asset, <factors>, <daily factors>, label``.

    The panel is the single input both training and inference read, so a
    mismatch between them is impossible by construction.
    """
    if minute_bars.is_empty():
        return pl.DataFrame({"date": [], "asset": []})
    features = compute_minute_features(minute_bars, feature_ids)
    labelled = compute_minute_labels(minute_bars)
    if "exit_date" not in labelled.columns:
        labelled = labelled.with_columns(pl.lit(None, dtype=pl.Datetime("us")).alias("exit_date"))
    columns = ["date", "asset", "exit_date", "label"] + [
        name for name in ("entry_date",) if name in labelled.columns
    ]
    labels = labelled.select(columns).with_columns(pl.col("date").cast(features.schema["date"]))
    panel = features.join(labels, on=["date", "asset"], how="left")
    if daily_bars is not None and not daily_bars.is_empty():
        aligned = align_daily_to_slots(
            panel.select(["date", "asset"]), daily_feature_frame(daily_bars)
        )
        panel = panel.join(aligned, on=["date", "asset"], how="left")
    return panel.sort(["date", "asset"])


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
    return standardize_features(panel, list(raw_columns))


def training_rows(
    standardized: pl.DataFrame,
    decision_time: dt.datetime,
    *,
    train_window_bars: int = 480,
) -> pl.DataFrame:
    """Return the labelled rows a model may train on at ``decision_time``.

    Purge runs before the window is cut, so a label whose exit bar closes after
    the decision instant can never enter training even if it is the most recent
    row in the frame.
    """
    if standardized.is_empty() or "label" not in standardized.columns:
        return standardized.head(0)
    matured = standardized.filter(purge_mask(standardized, decision_time))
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
    "daily_feature_frame",
    "feature_columns",
    "rank_slot",
    "standardize_panel",
    "training_rows",
]
