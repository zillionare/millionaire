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
  the decision instant, plus an optional ``embargo_bars`` gap that reserves the
  newest closed decision slots before the window is cut.

Everything here is pure so the golden tests can recompute it by hand.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import polars as pl

from quantide.factors.alpha import _zscore_1d, standardize_features
from quantide.factors.minute_factors import MINUTE_FACTOR_IDS, compute_minute_features
from quantide.factors.registry import compute_feature_panel
from quantide.strategies.example._ml_intraday_labels import (
    ReturnLabelSpec,
    compute_minute_labels,
    embargo_cutoff,
    matured_mask,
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


def _filter_valid_columns(frame: pl.DataFrame, columns: Sequence[str]) -> pl.DataFrame:
    """Exclude rows where any named factor is null, NaN or non-finite."""
    cols = [col for col in dict.fromkeys(columns) if col in frame.columns]
    if not cols or frame.is_empty():
        return frame
    mask = pl.all_horizontal(
        *(pl.col(col).is_not_null() & pl.col(col).cast(pl.Float64).is_finite() for col in cols)
    )
    return frame.filter(mask)


def _filter_valid_cross_interval(
    frame: pl.DataFrame, feature_ids: Sequence[str] | None = None
) -> pl.DataFrame:
    """Exclude rows where any cross-interval factor is null, NaN or non-finite (D-39)."""
    cols = _cross_interval_columns(frame, feature_ids)
    if not cols or frame.is_empty():
        return frame
    return _filter_valid_columns(frame, cols)


class ExplanationUnavailable(RuntimeError):
    """No SHAP may be reported: the model/input pair cannot be verified.

    ``reason`` is a stable code (``model_not_trained``, ``feature_mismatch``,
    ``slot_mismatch``, ``asset_not_in_slot``, ``no_decision``) so a caller can
    surface why instead of inventing a number or a model reference.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason


@dataclass(frozen=True)
class FeatureBinding:
    """One model column bound to the factor it was actually computed from.

    ``factor_id`` is the original declared factor (e.g. ``bias_5``), never the
    aligned panel column (``bias_5_d1``); ``source_interval`` comes from factor
    metadata, never from an ``_d1``/``_z`` suffix guess.
    """

    factor_id: str
    source_interval: str
    input_column: str
    model_column: str
    cross_interval: bool = False

    def payload(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "source_interval": self.source_interval,
            "input_column": self.input_column,
            "model_column": self.model_column,
        }


def _append_binding(
    bindings: list[FeatureBinding],
    seen_columns: dict[str, FeatureBinding],
    seen_factors: set[str],
    binding: FeatureBinding,
) -> None:
    if binding.factor_id in seen_factors:
        raise ValueError(f"因子重复绑定: {binding.factor_id}")
    existing = seen_columns.get(binding.model_column)
    if existing is not None:
        raise ValueError(
            "对齐后的模型列名冲突: "
            f"{binding.model_column} 同时来自 {existing.factor_id}"
            f"({existing.source_interval}) 与 {binding.factor_id}"
            f"({binding.source_interval})"
        )
    seen_factors.add(binding.factor_id)
    seen_columns[binding.model_column] = binding
    bindings.append(binding)


def bind_feature_columns(
    minute_features: Sequence[str],
    daily_features: Sequence[str],
) -> tuple[FeatureBinding, ...]:
    """Bind raw factor IDs, declared source intervals and model columns in order.

    The split comes from the strategy's resolved selection (``factor_intervals_map``),
    so a 30m plugin named like ``ai_native_d1`` stays ``30m`` and a real daily
    factor ``bias_5`` is recorded as ``bias_5`` even though its panel column is
    ``bias_5_d1``.  An aligned name that collides with another factor's model
    column is rejected here, before training or explanation.
    """
    from quantide.factors.registry import factor_interval

    bindings: list[FeatureBinding] = []
    seen_columns: dict[str, FeatureBinding] = {}
    seen_factors: set[str] = set()
    for name in dict.fromkeys(minute_features):
        interval = factor_interval(name)
        if interval != "30m":
            raise ValueError(f"因子 {name} 的声明周期为 {interval}，不能作为 30m 模型输入")
        _append_binding(
            bindings,
            seen_columns,
            seen_factors,
            FeatureBinding(name, interval, name, f"{name}_z", False),
        )
    for name in dict.fromkeys(daily_features):
        interval = factor_interval(name)
        if interval == "30m":
            raise ValueError(f"因子 {name} 声明为 30m，不能放在日线对齐列表")
        aligned = f"{name}_d1"
        _append_binding(
            bindings,
            seen_columns,
            seen_factors,
            FeatureBinding(name, interval, aligned, f"{aligned}_z", True),
        )
    return tuple(bindings)


def _known_factor_intervals() -> dict[str, str]:
    from quantide.factors.registry import all_factor_ids, factor_intervals_map

    ids = set(all_factor_ids(None)) | set(all_factor_ids("30m"))
    return factor_intervals_map(sorted(ids))


def resolve_feature_bindings(columns: Sequence[str]) -> tuple[FeatureBinding, ...]:
    """Resolve bindings for direct model construction using factor metadata.

    Used by direct/legacy callers that only pass panel column names.  A column
    that is itself a declared factor wins over an ``_d1`` suffix interpretation,
    so a 30m factor named ``ai_native_d1`` is never mistaken for a daily
    alignment.  Ambiguous or unknown-source columns are rejected.
    """
    known = _known_factor_intervals()
    bindings: list[FeatureBinding] = []
    seen_columns: dict[str, FeatureBinding] = {}
    seen_factors: set[str] = set()
    for column in dict.fromkeys(columns):
        name = column[:-2] if column.endswith("_z") else column
        if name in known:
            interval = known[name]
            if interval == "30m":
                binding = FeatureBinding(name, interval, name, f"{name}_z", False)
            else:
                aligned = f"{name}_d1"
                binding = FeatureBinding(name, interval, aligned, f"{aligned}_z", True)
        elif name.endswith("_d1") and name[:-3] in known:
            base = name[:-3]
            interval = known[base]
            binding = FeatureBinding(base, interval, name, f"{name}_z", interval != "30m")
        else:
            raise ValueError(
                f"无法从因子元数据确认 {column} 的原始 ID 或来源周期；请传入显式 FeatureBinding"
            )
        _append_binding(bindings, seen_columns, seen_factors, binding)
    return tuple(bindings)


@dataclass
class MinuteRankModel:
    """A fitted LightGBM regressor plus the provenance a verdict depends on."""

    #: Model column names in the exact training/inference order (``*_z``).
    feature_ids: tuple[str, ...] = ()
    #: One binding per model column, same order: raw factor ID, declared source
    #: interval, panel input column and model column.
    bindings: tuple[FeatureBinding, ...] = ()
    fitted_rows: int = 0
    train_start: str = ""
    train_end: str = ""
    #: Decision slots reserved between the last training exit and the decision.
    embargo_bars: int = 0
    label_spec: dict[str, str] = field(default_factory=lambda: MINUTE_LABEL_SPEC.as_dict())
    _model: Any = None

    @property
    def ready(self) -> bool:
        return self._model is not None

    @property
    def raw_feature_ids(self) -> tuple[str, ...]:
        """Raw factor IDs behind ``feature_ids``, in fitted order."""
        return tuple(binding.factor_id for binding in self.bindings)

    @property
    def feature_sources(self) -> tuple[str, ...]:
        """Declared source interval per model column, in fitted order."""
        return tuple(binding.source_interval for binding in self.bindings)

    def _resolved_bindings(self) -> tuple[FeatureBinding, ...]:
        if self.bindings:
            return self.bindings
        return resolve_feature_bindings(self.feature_ids or feature_columns())

    def fit(
        self, panel: pl.DataFrame, label_col: str = "label", *, embargo_bars: int = 0
    ) -> MinuteRankModel:
        """Fit on matured rows only; cross-interval nulls are excluded (D-39).

        ``embargo_bars`` is stored in the model's provenance so a report can
        verify the gap a decision was trained with; the rows themselves are
        already embargo-filtered by :func:`training_rows` before they get here.
        """
        bindings = self._resolved_bindings()
        model_columns = tuple(binding.model_column for binding in bindings)
        cross_columns = [binding.input_column for binding in bindings if binding.cross_interval]
        usable = panel.filter(pl.col(label_col).is_not_null() & pl.col(label_col).is_finite())
        usable = _filter_valid_columns(usable, cross_columns)
        if usable.height < MIN_TRAINING_ROWS:
            raise InsufficientMinuteTrainingData(
                f"30 分钟训练样本不足：{usable.height} < {MIN_TRAINING_ROWS}"
            )
        import lightgbm as lgb

        x = usable.select(model_columns).fill_null(0.0).fill_nan(0.0).to_numpy().astype(np.float64)
        y = usable[label_col].to_numpy().astype(np.float64)
        model = lgb.LGBMRegressor(**LIGHTGBM_PARAMS)
        # Bind the real factor names (not ``Column_0``) so a contribution column
        # can be checked against the factor it claims to explain.
        model.fit(x, y, feature_name=list(model_columns))
        self._model = model
        self.feature_ids = model_columns
        self.bindings = bindings
        self.fitted_rows = usable.height
        self.embargo_bars = max(0, int(embargo_bars))
        dates = usable["date"].to_list()
        self.train_start = str(min(dates))
        self.train_end = str(max(dates))
        return self

    def input_matrix(self, cross_section: pl.DataFrame) -> np.ndarray:
        """Select the model columns in fitted order — the one input it scores."""
        return (
            cross_section.select(self.feature_ids)
            .fill_null(0.0)
            .fill_nan(0.0)
            .to_numpy()
            .astype(np.float64)
        )

    def score(self, cross_section: pl.DataFrame) -> list[float]:
        """Predict one slot's cross-section in the fitted feature order."""
        if self._model is None:
            raise InsufficientMinuteTrainingData("模型尚未训练")
        if cross_section.is_empty():
            return []
        booster = getattr(self._model, "booster_", None)
        predict = booster.predict if booster is not None else self._model.predict
        return [float(value) for value in predict(self.input_matrix(cross_section))]

    def provenance(self) -> dict[str, Any]:
        """Describe the trained model without exposing a fabricated reference."""
        return {
            "engine": "LightGBM",
            # The model lives only in this run; nothing is persisted, so there
            # is no model_ref to report and callers must not invent one.
            "origin": "run_model",
            "model_ref": "",
            "model_digest": self.digest(),
            "feature_columns": list(self.feature_ids),
            "raw_features": list(self.raw_feature_ids),
            "feature_sources": list(self.feature_sources),
            "feature_bindings": [binding.payload() for binding in self.bindings],
            "fitted_rows": self.fitted_rows,
            "train_start": self.train_start,
            "train_end": self.train_end,
            "embargo_bars": self.embargo_bars,
            "label_spec": dict(self.label_spec),
        }

    def digest(self) -> str:
        """Content digest of the fitted booster, used to verify one model per run."""
        booster = getattr(self._model, "booster_", None)
        if booster is None:
            return ""
        model_to_string = getattr(booster, "model_to_string", None)
        if not callable(model_to_string):
            return ""
        return hashlib.sha256(str(model_to_string()).encode("utf-8")).hexdigest()


def _booster_feature_names(model: MinuteRankModel) -> list[str]:
    booster = getattr(model._model, "booster_", None)
    if booster is None:
        return []
    return [str(name) for name in booster.feature_name()]


def _verify_slot_input(
    model: MinuteRankModel,
    cross_section: pl.DataFrame,
    asset: str,
    slot: dt.datetime,
) -> tuple[list[str], int]:
    """Refuse rather than score when the model/input/slot/asset cannot be verified.

    The frozen input must carry a ``date`` column that is exactly the declared
    slot, and the requested asset must appear exactly once.  A missing slot
    column or a duplicated asset is refused, never silently mapped to the first
    row.  Column *order* is irrelevant because selection is by bound name.
    """
    if not model.ready or not model.feature_ids:
        raise ExplanationUnavailable("model_not_trained", "模型尚未训练，不能生成 SHAP")
    if cross_section.is_empty():
        raise ExplanationUnavailable("empty_input", "该槽位截面为空，不能生成 SHAP")
    if _booster_feature_names(model) != list(model.feature_ids):
        raise ExplanationUnavailable(
            "feature_mismatch",
            "模型列名/顺序与训练特征不一致，不能核对贡献归属",
        )
    if not (len(model.raw_feature_ids) == len(model.feature_sources) == len(model.feature_ids)):
        raise ExplanationUnavailable(
            "feature_mismatch", "模型因子名/来源周期/列序没有一一绑定，不能生成 SHAP"
        )
    missing = [name for name in model.feature_ids if name not in cross_section.columns]
    if missing:
        raise ExplanationUnavailable(
            "feature_mismatch", "冻结输入缺少模型列: " + ", ".join(missing)
        )
    for column in ("date", "asset"):
        if column not in cross_section.columns:
            raise ExplanationUnavailable(
                "slot_mismatch", f"冻结输入缺少 {column} 列，无法核对槽位/资产身份"
            )
    slot_naive = slot.replace(tzinfo=None) if slot.tzinfo is not None else slot
    dates = {
        value.replace(tzinfo=None) if isinstance(value, dt.datetime) else value
        for value in cross_section["date"].to_list()
    }
    if dates != {slot_naive}:
        raise ExplanationUnavailable("slot_mismatch", "冻结输入不是声明槽位的截面，不能生成 SHAP")
    assets = [str(value) for value in cross_section["asset"].to_list()]
    matches = [index for index, value in enumerate(assets) if value == asset]
    if not matches:
        raise ExplanationUnavailable("asset_not_in_slot", f"{asset} 不在该槽位截面内")
    if len(matches) > 1:
        raise ExplanationUnavailable(
            "duplicate_asset",
            f"{asset} 在该槽位截面出现 {len(matches)} 次，无法唯一核对身份",
        )
    return assets, matches[0]


def _feature_rows(
    model: MinuteRankModel,
    row: dict[str, Any],
    x_row: np.ndarray,
    shap_row: np.ndarray,
    contribution_row: np.ndarray,
) -> list[dict[str, Any]]:
    """One row per model column, in model order, bound to its factor and source.

    Rows stay in the booster's column order so each row's ``raw_contribution``
    lines up positionally with the record's ``raw_contributions`` vector; the
    report rejects a relabelled, reordered or swapped row instead of silently
    reattributing a value to another factor.
    """
    rows: list[dict[str, Any]] = []
    for position, binding in enumerate(model.bindings):
        value = row.get(binding.input_column)
        rows.append(
            {
                "name": binding.model_column,
                "raw_feature": binding.factor_id,
                "input_column": binding.input_column,
                "source_interval": binding.source_interval,
                "value": None if value is None else float(value),
                "z": float(x_row[position]),
                "raw_contribution": float(shap_row[position]),
                "total": float(contribution_row[position]),
            }
        )
    return rows


@dataclass(frozen=True)
class _SlotNumbers:
    """Raw TreeSHAP plus the normalized view the attribution panel consumes."""

    x_row: np.ndarray
    raw: np.ndarray
    shap_row: np.ndarray
    scores: np.ndarray
    contributions: np.ndarray
    raw_baseline: float
    baseline: float


def _slot_numbers(model: MinuteRankModel, cross_section: pl.DataFrame, index: int) -> _SlotNumbers:
    x = model.input_matrix(cross_section)
    booster = model._model.booster_
    raw = np.asarray(booster.predict(x), dtype=np.float64)
    shap = np.asarray(booster.predict(x, pred_contrib=True), dtype=np.float64)
    scale = float(np.std(raw)) + 1e-6
    raw_baseline = float(shap[index][-1])
    return _SlotNumbers(
        x_row=x[index],
        raw=raw,
        shap_row=shap[index],
        scores=_zscore_1d(raw),
        contributions=shap[index][:-1] / scale,
        raw_baseline=raw_baseline,
        baseline=(raw_baseline - float(np.mean(raw))) / scale,
    )


def explain_slot(
    model: MinuteRankModel,
    cross_section: pl.DataFrame,
    asset: str,
    *,
    slot: dt.datetime,
) -> dict[str, Any]:
    """TreeSHAP for one asset from the *actual* model and this slot's frozen input.

    Only the real fitted LightGBM instance may produce ``treeshap`` numbers.  If
    the model is untrained, the booster's bound column names/order do not match
    the model's declared columns, the frozen input is missing a column or the
    requested asset, or the input is not the declared slot, this raises
    :class:`ExplanationUnavailable` rather than returning a number.
    """
    assets, index = _verify_slot_input(model, cross_section, asset, slot)
    numbers = _slot_numbers(model, cross_section, index)
    slot_naive = slot.replace(tzinfo=None) if slot.tzinfo is not None else slot
    ranked = sorted(range(len(assets)), key=lambda i: (-numbers.scores[i], assets[i]))
    return {
        "asset": asset,
        "date": slot_naive.date().isoformat(),
        "slot": slot_naive.isoformat(),
        "engine": "LightGBM",
        "explanation_kind": "treeshap",
        "model_origin": "run_model",
        "model_ref": "",
        "model": model.provenance(),
        "score": float(numbers.scores[index]),
        "baseline": numbers.baseline,
        "raw_prediction": float(numbers.raw[index]),
        "raw_baseline": numbers.raw_baseline,
        "raw_contributions": [float(value) for value in numbers.shap_row[:-1]],
        "rank": ranked.index(index) + 1,
        "cross_section": len(assets),
        "features": _feature_rows(
            model,
            cross_section.row(index, named=True),
            numbers.x_row,
            numbers.shap_row,
            numbers.contributions,
        ),
    }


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


def window_dates(rows: pl.DataFrame, train_window_bars: int) -> list[dt.datetime]:
    """Return the last ``train_window_bars`` distinct timestamps of ``rows``.

    The training window is counted in **decision bars**, not panel rows: each
    distinct ``date`` is one 30m timestamp at which every eligible asset is a
    candidate.  Counting rows instead would shrink a 480-bar, ~60-session
    window to the last two sessions for a 30-asset pool.
    """
    limit = max(1, train_window_bars)
    dates = rows["date"].unique().sort()
    return dates.tail(limit).to_list()


def training_rows(
    standardized: pl.DataFrame,
    decision_time: dt.datetime,
    *,
    train_window_bars: int = 480,
    feature_ids: tuple[str, ...] | None = None,
    cross_interval_columns: Sequence[str] | None = None,
    embargo_bars: int = 0,
) -> pl.DataFrame:
    """Return the labelled rows a model may train on at ``decision_time``.

    Order is fixed and causal: purge labels whose exit bar has not closed by the
    decision instant (and, when ``embargo_bars > 0``, also those exiting inside
    the gap — see :func:`quantide.strategies.example._ml_intraday_labels.embargo_cutoff`),
    drop cross-interval rows with null/NaN/non-finite values (D-39), then keep
    **every asset's rows at the last ``train_window_bars`` distinct matured
    timestamps** — a per-timestamp window, never the last N rows.  Purge and
    validity run before the window so an invalid row cannot occupy a slot that a
    valid bar at the same timestamp would fill.  Callers that already know the
    bound cross-interval columns should pass them explicitly instead of relying
    on an ``_d1`` suffix guess.

    ``embargo_bars`` defaults to ``0`` (plain purge) so existing direct callers
    keep their exact behaviour.
    """
    if standardized.is_empty() or "label" not in standardized.columns:
        return standardized.head(0)
    cutoff = embargo_cutoff(standardized["date"], decision_time, embargo_bars)
    if cutoff is None:
        # Fewer closed slots than the gap: nothing can train yet.
        return standardized.head(0)
    matured = standardized.filter(matured_mask(standardized, cutoff))
    if matured.is_empty():
        return matured
    if cross_interval_columns is not None:
        matured = _filter_valid_columns(matured, cross_interval_columns)
    else:
        matured = _filter_valid_cross_interval(matured, feature_ids)
    if matured.is_empty():
        return matured
    keep = window_dates(matured, train_window_bars)
    window = pl.Series("_window", keep, dtype=matured.schema["date"])
    selected = matured.filter(pl.col("date").is_in(window.implode()))
    # Deterministic tie ordering: timestamp then asset, regardless of input order.
    return selected.sort(["date", "asset"])


def rank_cross_section(cross: pl.DataFrame, scores: Sequence[float]) -> list[dict[str, Any]]:
    """Sort one already-frozen slot cross-section by score, best first."""
    rows: list[dict[str, Any]] = [
        {"asset": str(row["asset"]), "score": score, "close": row.get("close")}
        for row, score in zip(cross.iter_rows(named=True), scores, strict=True)
    ]
    rows.sort(key=lambda item: (-float(item["score"]), str(item["asset"])))
    return [{"rank": index + 1, **item} for index, item in enumerate(rows)]


def rank_slot(
    model: MinuteRankModel, panel: pl.DataFrame, slot: dt.datetime
) -> list[dict[str, Any]]:
    """Score and sort one closed slot's candidates, best first."""
    slot = slot.replace(tzinfo=None) if slot.tzinfo is not None else slot
    cross = panel.filter(pl.col("date").cast(pl.Datetime("ms")) == slot)
    if cross.is_empty():
        return []
    return rank_cross_section(cross, model.score(cross))


@dataclass(frozen=True)
class DecisionExplanationContext:
    """The actual model instance and frozen input used to score one slot."""

    slot: dt.datetime
    model: MinuteRankModel
    cross_section: pl.DataFrame


__all__ = [
    "DEFAULT_DAILY_FEATURES",
    "DecisionExplanationContext",
    "ExplanationUnavailable",
    "FeatureBinding",
    "InsufficientMinuteTrainingData",
    "LIGHTGBM_PARAMS",
    "MINUTE_LABEL_SPEC",
    "MinuteRankModel",
    "align_daily_to_slots",
    "bind_feature_columns",
    "build_minute_panel",
    "cross_interval_missing",
    "daily_feature_frame",
    "daily_source_day",
    "explain_slot",
    "feature_columns",
    "rank_cross_section",
    "rank_slot",
    "resolve_feature_bindings",
    "standardize_panel",
    "training_rows",
    "window_dates",
]
