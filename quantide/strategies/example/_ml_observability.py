"""Training provenance and full cross-section ranking for the ML example.

A model artifact must answer *which matured samples* a fit consumed, not just
which history window it was offered, and a decision record must show the whole
scored cross-section rather than only the top-K that became targets.  Both
derivations live here so the strategy and support modules keep their size
budget and every caller shares one definition of "ranked".
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from typing import Any

import numpy as np
import polars as pl

from quantide.strategies.example._ml_labels import _authoritative_exit_dates


def _as_date(value: Any) -> datetime.date | None:
    """Coerce a Polars date scalar (or datetime) into a plain ``date``."""
    if isinstance(value, datetime.datetime):
        return value.date()
    return value if isinstance(value, datetime.date) else None


def _iso(value: Any) -> str:
    """Format a date-like value as ISO text, or ``""`` when unknown."""
    day = _as_date(value)
    return day.isoformat() if day is not None else ""


def exit_session(
    dates: list[datetime.date], matured_end: datetime.date | None, horizon: int
) -> datetime.date | None:
    """Return the authoritative forward-horizon exit session of ``matured_end``."""
    if matured_end is None:
        return None
    mapping = _authoritative_exit_dates(dates, horizon) or {}
    return mapping.get(matured_end)


def training_provenance(
    valid_train: pl.DataFrame,
    hist_df: pl.DataFrame,
    horizon: int,
) -> dict[str, Any]:
    """Describe the matured samples a fit actually consumed.

    ``matured_train_end`` is the newest signal date whose forward label was
    already realized inside the supplied history, so the exit session it was
    labelled on (``exit_end``) never lies beyond ``panel_cutoff``.
    """
    dates = sorted({day for day in hist_df["date"].to_list() if isinstance(day, datetime.date)})
    matured_end = _as_date(valid_train["date"].max())
    return {
        "train_start": _iso(valid_train["date"].min()),
        "matured_train_end": _iso(matured_end),
        "exit_end": _iso(exit_session(dates, matured_end, horizon)),
        "panel_cutoff": _iso(hist_df["date"].max()),
        "fitted_rows": int(valid_train.height),
        "fitted_assets": int(valid_train["asset"].n_unique()),
    }


def fit_training_frame(
    hist_df: pl.DataFrame,
    train_window: int = 45,
    horizon: int = 3,
    use_lightgbm: bool = True,
    feature_cols: list[str] | None = None,
    label_cache_key: tuple[Any, ...] | None = None,
    label_kind: str = "raw_return",
    seed: int = 42,
) -> tuple[object | None, str, pl.DataFrame]:
    """Fit the ranking model and return the exact training rows it consumed."""
    from quantide.strategies.example import _ml_support

    if use_lightgbm and not _ml_support._HAS_LIGHTGBM:
        raise ModuleNotFoundError(
            "LightGBM is required when use_lightgbm=True "
            "(silent fallback to Prior-Ridge is disabled)"
        )
    z_cols, valid_train = _ml_support._training_feature_panel(
        feature_cols, label_cache_key, hist_df, horizon, train_window, label_kind
    )
    x_train = valid_train.select(z_cols).fill_null(0.0).fill_nan(0.0).to_numpy().astype(np.float64)
    y_train = valid_train["label_y"].fill_null(0.0).fill_nan(0.0).to_numpy().astype(np.float64)
    if use_lightgbm:
        if len(x_train) < 30:
            raise _ml_support.InsufficientTrainingDataError(
                f"LightGBM 训练样本不足：{len(x_train)} < 30 行"
            )
        return _ml_support._fit_lightgbm(x_train, y_train, seed=seed), "LightGBM", valid_train
    if len(x_train) >= 8:
        return _ml_support._fit_ridge(x_train, y_train), "Prior-Ridge", valid_train
    return None, "Prior-Ridge", valid_train


def fit_ml_model_with_provenance(
    hist_df: pl.DataFrame,
    train_window: int = 45,
    horizon: int = 3,
    use_lightgbm: bool = True,
    feature_cols: list[str] | None = None,
    label_cache_key: tuple[Any, ...] | None = None,
    label_kind: str = "raw_return",
    seed: int = 42,
) -> tuple[object | None, str, dict[str, Any]]:
    """Fit the ranking model and report the matured samples it consumed.

    The target is the future ``horizon``-trading-day close return computed from
    ``hist_df``.  The caller MUST still filter the training frame strictly
    before the signal date; this function defines no exit rule.
    """
    model, engine, valid_train = fit_training_frame(
        hist_df,
        train_window,
        horizon,
        use_lightgbm,
        feature_cols,
        label_cache_key,
        label_kind,
        seed,
    )
    provenance = training_provenance(valid_train, hist_df, horizon)
    _LAST_PROVENANCE.set(dict(provenance))
    return model, engine, provenance


#: Keep concurrent fits from consuming each other's evidence via the legacy fit API.
_LAST_PROVENANCE: ContextVar[dict[str, Any] | None] = ContextVar("fit_provenance", default=None)


def clear_last_provenance() -> None:
    """Discard any provenance left behind by an earlier fit in this context."""
    _LAST_PROVENANCE.set(None)


def take_last_provenance() -> dict[str, Any]:
    """Consume this context's last fit without affecting other fits."""
    provenance = _LAST_PROVENANCE.get()
    clear_last_provenance()
    return provenance or {}


#: Provenance fields persisted with a model artifact and republished per decision.
PROVENANCE_KEYS = (
    "train_start",
    "matured_train_end",
    "exit_end",
    "panel_cutoff",
    "fitted_rows",
    "fitted_assets",
)

_PROVENANCE_DEFAULTS: dict[str, Any] = {
    "train_start": "",
    "matured_train_end": "",
    "exit_end": "",
    "panel_cutoff": "",
    "fitted_rows": 0,
    "fitted_assets": 0,
}


def extract_saved_provenance(extra: Mapping[str, Any] | None) -> dict[str, Any]:
    """Read the persisted provenance fields out of ``ModelArtifact.extra``."""
    source = extra or {}
    return {key: source[key] for key in PROVENANCE_KEYS if key in source}


def strategy_provenance(strategy: Any) -> dict[str, Any]:
    """Combine static training metadata with the last fit's provenance."""
    effective = getattr(strategy, "_model_effective_from", None)
    data: dict[str, Any] = {
        "engine": str(getattr(strategy, "_model_engine", "") or ""),
        "model_ref": str(getattr(strategy, "_model_ref", "") or ""),
        "effective_from": effective.isoformat() if isinstance(effective, datetime.date) else "",
        "train_window": int(getattr(strategy, "train_window", 0) or 0),
        "future_return_horizon": int(getattr(strategy, "future_return_horizon", 0) or 0),
        "retrain_days": int(getattr(strategy, "retrain_days", 0) or 0),
        "label_kind": str(getattr(strategy, "label_kind", "") or ""),
    }
    data.update(dict(_PROVENANCE_DEFAULTS))
    data.update(dict(getattr(strategy, "_model_provenance", {}) or {}))
    return data


def build_full_ranking(
    cross_df: pl.DataFrame,
    model: object | None,
    engine: str,
    feature_cols: Sequence[str] | None,
) -> list[dict[str, Any]]:
    """Score (or reuse) a cross-section and list every asset by model score."""
    from quantide.strategies.example import _ml_support

    if cross_df.is_empty():
        return []
    scores = _ml_support._score_cross_section(cross_df, model, engine, feature_cols)
    scored_df = cross_df.with_columns(pl.Series("ml_score", scores))
    return [{**row, "ml_score": round(row["ml_score"], 6)} for row in full_ranking_rows(scored_df)]


def resolve_decision_full_ranking(
    last_full: list[dict[str, Any]] | None,
    ranked: list[dict[str, Any]],
    full_ranks: Mapping[str, int],
) -> list[dict[str, Any]]:
    """Return the decision's full ranking, rebuilding scores from ``ranked``."""
    if last_full:
        return list(last_full)
    scores = {str(item.get("asset")): float(item.get("ml_score") or 0.0) for item in ranked}
    return [
        {"rank": int(rank), "asset": str(asset), "ml_score": scores.get(str(asset), 0.0)}
        for asset, rank in sorted(full_ranks.items(), key=lambda item: (item[1], item[0]))
    ]


def full_ranking_rows(scored_df: pl.DataFrame) -> list[dict[str, Any]]:
    """List every scored asset of a cross-section, best model score first."""
    if scored_df.is_empty():
        return []
    ordered = scored_df.sort(["ml_score", "asset"], descending=[True, False])
    return [
        {
            "rank": rank,
            "asset": str(row["asset"]),
            "ml_score": float(row.get("ml_score") or 0.0),
        }
        for rank, row in enumerate(ordered.iter_rows(named=True), start=1)
    ]


def remember_full_ranking(strategy: Any, scored_df: pl.DataFrame) -> None:
    """Publish this call's full cross-section ranking on ``strategy``."""
    if strategy is None:
        return
    strategy._last_full_ranking = full_ranking_rows(scored_df)


__all__ = [
    "PROVENANCE_KEYS",
    "build_full_ranking",
    "clear_last_provenance",
    "exit_session",
    "extract_saved_provenance",
    "fit_ml_model_with_provenance",
    "fit_training_frame",
    "full_ranking_rows",
    "remember_full_ranking",
    "resolve_decision_full_ranking",
    "strategy_provenance",
    "take_last_provenance",
    "training_provenance",
]
