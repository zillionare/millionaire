"""A股动量与趋势反转机器学习选股策略 (LightGBM 截面排序).

Universe selection (all applied to the point-in-time cross-section):
- ``market_cap_trim`` (default): drop the largest and smallest share by
  point-in-time ``total_mv``, then cap to ``universe_size``.
- ``index_pit``: the full union of the selected indices' visible historical
  constituents, intersected with the tradable PIT cross-section.  No random
  seed and no ``universe_size`` truncation apply.
- ``random_sample``: seed-stable blake2b ordering (never Python ``hash()``),
  capped to ``universe_size``.
"""

from __future__ import annotations

import datetime
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np
import polars as pl

if TYPE_CHECKING:
    from quantide.strategies.example._ml_explanation import MLExplanation
    from quantide.strategies.example.lightgbm_1d import LightGBM1DStrategy

from quantide.config.settings import get_data_home
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.daily_basic import daily_basic
from quantide.data.models.stocks import stock_list
from quantide.factors.alpha import _zscore_1d
from quantide.factors.registry import all_factor_ids, catalog_version, factor_version
from quantide.factors.universe import (
    UniverseFilterConfig,
    attach_status_contract,
    filter_universe_for_date,
    load_st_status_frame,
)
from quantide.strategies.example._ml_labels import (
    LABEL_KINDS as LABEL_KINDS,
)
from quantide.strategies.example._ml_labels import (
    _cross_section_label,
    compute_future_close_return_labels,
)
from quantide.strategies.example._ml_listing import _apply_listing_eligibility
from quantide.strategies.example._ml_observability import (
    clear_last_provenance,
    take_last_provenance,
)
from quantide.strategies.example._ml_observability import (
    fit_ml_model_with_provenance as _fit_ml_model_with_provenance,
)
from quantide.strategies.example._ml_signals import (
    describe_kline_pattern as _describe_kline_pattern,
)
from quantide.strategies.example._ml_universe import (
    _INDEX_POOL_CACHE as _INDEX_POOL_CACHE,
)
from quantide.strategies.example._ml_universe import (
    IndexPitUnavailableError as IndexPitUnavailableError,
)
from quantide.strategies.example._ml_universe import (
    _index_pit_universe as _index_pit_universe,
)
from quantide.strategies.example._ml_universe import (
    _require_index_pit_universe as _require_index_pit_universe,
)


class InsufficientTrainingDataError(RuntimeError):
    """Raised when a training frame has no realized forward-return labels."""


#: Universe modes accepted by the ML example, all applied to the PIT cross-section.
UNIVERSE_MODES = frozenset({"index_pit", "random_sample", "market_cap_trim"})

#: These modes promise the whole market/index union before their own sampling or
#: intersection step, so a legacy ``max_universe_size`` cap must not pre-truncate
#: them by market cap or traded amount.
UNCAPPED_UNIVERSE_MODES = frozenset({"index_pit", "random_sample"})


def universe_filter_for_mode(
    universe_filter: UniverseFilterConfig | None, mode: str
) -> UniverseFilterConfig:
    """Return the filter with the size cap removed for uncapped modes."""
    if universe_filter is None:
        return UniverseFilterConfig(max_universe_size=None, min_listing_days=0)
    uncapped = str(mode).strip() in UNCAPPED_UNIVERSE_MODES
    if uncapped and universe_filter.max_universe_size is not None:
        return replace(universe_filter, max_universe_size=None)
    return universe_filter


def _label_content_digest(hist_df: pl.DataFrame) -> str:
    columns = ["date", "asset", "close"]
    if "_eligible" in hist_df.columns:
        columns.append("_eligible")
    return hashlib.sha256(
        hist_df.select(columns).hash_rows(seed=0).to_numpy().tobytes()
    ).hexdigest()


def _training_feature_panel(
    feature_cols: Sequence[str] | None,
    label_cache_key: tuple[Any, ...] | None,
    hist_df: pl.DataFrame,
    horizon: int,
    train_window: int,
    label_kind: str = "raw_return",
) -> tuple[list[str], pl.DataFrame]:
    """Training feature panel."""
    selected_features = tuple(feature_cols or all_factor_ids("1d"))
    z_cols = [f"{c}_z" for c in selected_features]

    # A cache key is optional because callers without a stable panel identity
    # must not cache by ``id(hist_df)``: once that frame is released, Python can
    # reuse its id for a different panel.  Labels do not depend on the selected
    # features, so feature_cols intentionally stays out of this key.  The
    # current normalized feature columns are joined below on every invocation.
    label_key = None
    if label_cache_key is not None:
        history_key = (
            hist_df.height,
            hist_df["date"].min(),
            hist_df["date"].max(),
            hist_df["asset"].n_unique(),
        )
        label_key = (
            tuple(label_cache_key),
            history_key,
            _label_content_digest(hist_df),
            (id(calendar), getattr(calendar, "day_frames", None) is None),
            int(horizon),
            str(label_kind),
        )

    labels = _LABEL_CACHE.get(label_key) if label_key is not None else None
    labels = _training_return_labels(hist_df, horizon, label_key, labels, label_kind)

    # Labels may be reused across feature subsets, but the normalized inputs
    # must always come from the caller's historical frame.  This keeps feature
    # selection correct and limits the cached object to the small label table.
    labeled = hist_df.select(["date", "asset", *z_cols]).join(
        labels, on=["date", "asset"], how="inner"
    )
    eligible = pl.lit(True)
    if "_eligible" in labeled.columns:
        eligible = pl.col("_eligible").fill_null(False)
    valid_train = labeled.filter(
        eligible
        & pl.col("future_n_trading_day_close_return").is_not_null()
        & pl.col("future_n_trading_day_close_return").is_finite()
    )
    if valid_train.is_empty():
        raise InsufficientTrainingDataError("训练样本不足：没有可用的未来收盘收益标签")

    train_dates = valid_train["date"].unique().sort().tail(max(5, train_window))
    valid_train = valid_train.filter(pl.col("date").is_in(train_dates.to_list()))
    if valid_train.is_empty():
        raise InsufficientTrainingDataError("训练样本不足：训练窗口内没有可用的标签")

    valid_train = valid_train.with_columns(
        pl.col("future_n_trading_day_close_return").alias("label_y")
    )
    return z_cols, valid_train


def _attach_historical_eligibility(strategy: Any, frame: pl.DataFrame) -> pl.DataFrame:
    """Attach signal-date PIT eligibility without removing exit-price rows."""
    if frame.is_empty() or "date" not in frame.columns or "asset" not in frame.columns:
        return frame
    date_cols = [
        column
        for column in ("date", "asset", "is_st", "volume", "close", "high", "low", "up_limit")
        if column in frame.columns
    ]
    qualify = frame.select(date_cols).unique(["date", "asset"]).sort(["date", "asset"])
    counts: dict[str, int] = {}
    warnings: list[str] = []
    qualify = attach_status_contract(qualify, load_st_status_frame(), warnings, counts)
    diagnostics = getattr(strategy, "_universe_diagnostics", None)
    if isinstance(diagnostics, dict) and (warnings or counts):
        diagnostics["historical_eligibility"] = {
            "warnings": sorted(set(warnings)),
            "exclusion_counts": dict(counts),
            "start": str(qualify["date"].min()) if not qualify.is_empty() else None,
            "end": str(qualify["date"].max()) if not qualify.is_empty() else None,
        }
    if strategy.universe_filter.exclude_st:
        qualify = qualify.filter(~pl.col("is_st"))
    if strategy.universe_filter.exclude_suspended and "volume" in qualify.columns:
        qualify = qualify.filter(pl.col("volume").fill_null(0) > 0)
    if (
        strategy.universe_filter.exclude_limit_locked_on_close
        and str(strategy.fill_timing).lower() in {"auction_close", "auction", "close"}
        and {"close", "high", "low", "up_limit"}.issubset(qualify.columns)
    ):
        tolerance = pl.col("up_limit") * 0.001
        qualify = qualify.filter(
            ~(
                (pl.col("up_limit") > 0)
                & ((pl.col("high") - pl.col("low")).abs() <= 1e-12)
                & (pl.col("close") >= pl.col("up_limit") - tolerance)
            )
        )
    qualify = _apply_listing_eligibility(
        qualify, strategy.universe_filter.min_listing_days, diagnostics
    )
    eligible = qualify.select(["date", "asset"]).with_columns(pl.lit(True).alias("_eligible"))
    return frame.join(eligible, on=["date", "asset"], how="left").with_columns(
        pl.col("_eligible").fill_null(False)
    )


def _pit_fingerprint() -> tuple[object, ...]:
    """Lightweight revision fingerprint for PIT universe inputs.

    Only file stats are read here; the fingerprint is part of panel/explanation
    cache identity and must not walk market-scale Parquet contents per trade.
    """
    from quantide.data.source_identity import pit_input_signature

    return pit_input_signature(get_data_home())


def _append_ranked_candidates(
    ranked: pl.DataFrame,
    results: list[dict[str, Any]],
    date_str: str,
    model_engine: str,
) -> None:
    """Append ranked candidates."""
    for idx, row in enumerate(ranked.iter_rows(named=True), start=1):
        asset = str(row["asset"])
        close_val = float(row.get("close") or 0.0)
        ma_bounce = float(row.get("ma20_support_bounce") or 0.0)
        ma_align = float(row.get("ma_alignment") or 0.0)
        ma20_slp = float(row.get("ma20_slope") or 0.0)
        ma_support_val = round(ma_bounce + 0.5 * ma_align + 5.0 * max(ma20_slp, 0.0), 4)
        results.append(
            {
                "rank": idx,
                "asset": asset,
                "name": _resolve_stock_name(asset),
                "board": str(row.get("board") or "其他"),
                "close": round(close_val, 4),
                "ret_1d": round(float(row.get("ret_1d") or 0.0), 4),
                "ret_5d": round(float(row.get("ret_5d") or 0.0), 4),
                "ret_20d": round(float(row.get("ret_20d") or 0.0), 4),
                "ml_score": round(float(row.get("ml_score") or 0.0), 4),
                "rs_board_20d": round(float(row.get("rs_board_20d") or 0.0), 4),
                "ma_support": ma_support_val,
                "kline_pattern": _describe_kline_pattern(row),
                "signal_reason": _describe_signal_reason(row),
                "as_of_date": date_str,
                "model_engine": model_engine,
            }
        )


def _append_price_action_reasons(row: Mapping[str, Any], rs20: float, parts: list[str]) -> None:
    """Append momentum, resilience and candle signals to a stock explanation."""
    rs5 = float(row.get("rs_board_5d") or 0.0)
    if abs(rs20) >= abs(rs5) or rs20 > 0:
        parts.append(f"板块超额{rs20 * 100:+.1f}%")
    else:
        parts.append(f"5日超额{rs5 * 100:+.1f}%")

    ma20_bounce = float(row.get("ma20_support_bounce") or 0.0)
    ma20_slope = float(row.get("ma20_slope") or 0.0)
    ma_align = float(row.get("ma_alignment") or 0.0)
    sharpe_mom = float(row.get("sharpe_mom_20d") or 0.0)
    _describe_moving_average_signal(ma20_bounce, ma20_slope, ma_align, parts, sharpe_mom)

    clv_flow = float(row.get("clv_money_flow") or 0.0)
    intra_vs_over = float(row.get("intraday_vs_overnight_5d") or 0.0)
    resilience = float(row.get("downside_resilience") or 0.0)
    if clv_flow > 0.0:
        parts.append("日内资金净流入")
    elif intra_vs_over > 0.0:
        parts.append("盘中主力承接")
    elif resilience > 0.0:
        parts.append("逆市抗跌韧性")
    else:
        parts.append("短线反转修复")


try:
    import lightgbm as lgb

    _HAS_LIGHTGBM = True
except ImportError:  # pragma: no cover
    lgb = None  # type: ignore[assignment]
    _HAS_LIGHTGBM = False


#: 流水线版本（策略源码哈希）：策略逻辑变化时归因缓存自动失效
def _pipeline_version(source_file: str | Path | None = None) -> str:
    """Invalidate model artifacts when any implementation component changes."""
    digest = hashlib.sha256()
    source = Path(source_file) if source_file else Path(__file__).with_name("lightgbm_1d.py")
    digest.update(source.read_bytes())
    root = Path(__file__).resolve().parents[2]
    for path in (
        *(
            Path(__file__).with_name(name)
            for name in (
                "_ml_support.py",
                "_ml_explanation.py",
                "_ml_selection.py",
                "_ml_rebalance.py",
                "_ml_labels.py",
                "_ml_listing.py",
                "_ml_observability.py",
                "_ml_panel.py",
                "_ml_universe.py",
            )
        ),
        root / "factors/universe.py",
        root / "data/source_identity.py",
    ):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


PIPELINE_VERSION: str = _pipeline_version()


def _ranked_prediction_result(
    cross_df: pl.DataFrame,
    model: object | None,
    engine: str,
    feature_cols: Sequence[str] | None,
    target_date: datetime.date,
    top_k: int,
) -> tuple[list[dict[str, Any]], dict[str, float], dict[str, int]]:
    """Score a cross-section and expose candidates, prices and complete ranks."""
    scores = _score_cross_section(cross_df, model, engine, feature_cols)
    scored_df = cross_df.with_columns(pl.Series("ml_score", scores)).sort(
        ["ml_score", "asset"], descending=[True, False]
    )
    price_map = {
        str(r["asset"]): float(r["close"])
        for r in scored_df.select(["asset", "close"]).iter_rows(named=True)
    }
    full_ranks = {str(a): i for i, a in enumerate(scored_df["asset"].to_list(), start=1)}
    ranked = _format_candidate_rows(
        scored_df,
        target_date,
        engine,
        top_k,
    )
    return ranked, price_map, full_ranks


def _training_return_labels(
    hist_df: pl.DataFrame,
    horizon: int,
    label_key: tuple[Any, ...] | None,
    labels: pl.DataFrame | None,
    label_kind: str = "raw_return",
) -> pl.DataFrame:
    """Training return labels computed on eligible signal-date cross-sections."""
    if labels is None:
        raw = compute_future_close_return_labels(
            hist_df.select(["date", "asset", "close"]),
            horizon=horizon,
            label_kind="raw_return",
        ).select(["date", "asset", "future_n_trading_day_close_return"])
        if "_eligible" in hist_df.columns:
            eligible = hist_df.select(["date", "asset", "_eligible"])
            raw = raw.join(eligible, on=["date", "asset"], how="left").with_columns(
                pl.col("_eligible").fill_null(False)
            )
            if label_kind != "raw_return":
                ranked = _cross_section_label(raw.filter(pl.col("_eligible")), label_kind).select(
                    ["date", "asset", "future_n_trading_day_close_return"]
                )
                raw = raw.select(["date", "asset"]).join(ranked, on=["date", "asset"], how="left")
            else:
                raw = raw.with_columns(
                    pl.when(pl.col("_eligible"))
                    .then(pl.col("future_n_trading_day_close_return"))
                    .otherwise(pl.lit(None, dtype=pl.Float64))
                    .alias("future_n_trading_day_close_return")
                )
            if "_eligible" in raw.columns:
                raw = raw.drop("_eligible")
        elif label_kind != "raw_return":
            raw = _cross_section_label(raw, label_kind).select(
                ["date", "asset", "future_n_trading_day_close_return"]
            )
        labels = raw
        if label_key is not None:
            if len(_LABEL_CACHE) >= _LABEL_CACHE_MAX:
                _LABEL_CACHE.pop(next(iter(_LABEL_CACHE)))
            _LABEL_CACHE[label_key] = labels
    return labels


def _describe_moving_average_signal(
    ma20_bounce: float,
    ma20_slope: float,
    ma_align: float,
    parts: list[str],
    sharpe_mom: float,
) -> None:
    """Describe moving average signal."""
    if ma20_bounce > 0.5:
        parts.append("MA20回踩支撑")
    elif ma20_slope > 0.0:
        parts.append(f"MA20斜率向上({ma20_slope * 100:+.1f}%)")
    elif ma_align >= 0.66:
        parts.append("均线多头排列")
    else:
        parts.append(f"夏普动量{sharpe_mom:+.2f}")


def _resolve_explanation_training_windows(
    bt_end: datetime.date | None,
    bt_start: datetime.date | None,
    build_signal: datetime.date | None,
    refit_build: datetime.date | None,
    refit_signal: datetime.date | None,
    self: MLExplanation,
    signal_date: datetime.date,
) -> tuple[datetime.date | None, datetime.date | None, datetime.date | None]:
    """Resolve explanation training windows."""
    if bt_start is not None and bt_end is not None:
        try:
            build_signal, refit_build, refit_signal = self._replay_context(
                signal_date, bt_start, bt_end
            )
        except Exception:
            build_signal = refit_build = refit_signal = None
    return build_signal, refit_build, refit_signal


def _retrain_replay_model(
    hist_slice: pl.DataFrame,
    is_live: bool,
    self: LightGBM1DStrategy,
    signal_date: datetime.date,
) -> None:
    """Retrain replay model, deferring warm-up until labels are realized."""
    if is_live or not self._should_retrain(signal_date):
        return
    training_df = self._training_slice(hist_slice, signal_date)
    training_days = training_df["date"].n_unique() if not training_df.is_empty() else 0
    minimum_days = self.future_return_horizon + 1
    if training_days < minimum_days:
        self._model_pending = self._model is None
        self.log(
            f"训练样本不足：训练历史仅 {training_days} 个交易日，"
            f"至少需要 {minimum_days} 个；跳过 {signal_date} 调仓并等待行情积累",
            level="WARNING",
        )
        return
    clear_last_provenance()
    try:
        model, engine = _fit_ml_model(
            training_df,
            train_window=self.train_window,
            horizon=self.future_return_horizon,
            use_lightgbm=self.use_lightgbm,
            feature_cols=self.selected_features
            or all_factor_ids(getattr(self, "bar_interval", "1d")),
            label_cache_key=self._panel_cache_key(signal_date),
            label_kind=getattr(self, "label_kind", "raw_return"),
            seed=getattr(self, "seed", 42),
        )
    except InsufficientTrainingDataError as exc:
        self._model_pending = self._model is None
        self.log(f"训练样本不足：{exc}；跳过 {signal_date} 调仓", level="WARNING")
        return
    self._model_provenance = take_last_provenance()
    if model is None:
        self._model_pending = self._model is None
        self.log(f"训练样本不足：模型未就绪；跳过 {signal_date} 调仓", level="WARNING")
        return
    self._model = model
    self._model_engine = engine
    self._model_pending = False
    self._save_model_artifact(
        self._model,
        self._model_engine,
        training_df,
        effective_from=signal_date,
    )
    self._mark_retrained()


def _panel_identity(strategy: Any) -> tuple[Any, ...]:
    """Identify the catalog and exact factor versions used to build a panel.

    ``factor_version`` re-reads each factor's plugin record, and a backtest asks
    for this identity once per session.  The result only depends on the bar/pit
    fingerprints and the feature list, so it is memoized per strategy instance
    and recomputed whenever either fingerprint (or the feature list) changes.
    """
    bars, pit = _bars_fingerprint(), _pit_fingerprint()
    features = strategy.selected_features or all_factor_ids(strategy.bar_interval)
    memo = getattr(strategy, "_panel_identity_memo", None)
    if memo is not None and memo[:4] == (strategy.bar_interval, tuple(features), bars, pit):
        return cast("tuple[Any, ...]", memo[4])
    identity = (
        catalog_version(),
        strategy.bar_interval,
        tuple((name, factor_version(name)) for name in features),
        bars,
        pit,
    )
    try:
        strategy._panel_identity_memo = (
            strategy.bar_interval,
            tuple(features),
            bars,
            pit,
            identity,
        )
    except AttributeError:  # pragma: no cover - exotic strategy objects
        pass
    return identity


def _bars_fingerprint() -> tuple[object, ...]:
    """行情数据的轻量指纹（数据层切换或数据更新后使面板缓存失效）。

    面板缓存键依赖这个指纹。数据层未连接时 ``end`` 为 ``None``、``total_dates``
    为 0，指纹会退化成常量；此时把存储自身的标识也带上，避免一个进程里先后
    连接的两个行情库共用同一条缓存（风洞、回放与测试都可能在同进程切换数据）。
    """
    try:
        if not getattr(daily_bars, "_initialized", False):
            return ("disconnected", id(daily_bars))
        return (
            daily_bars.end,
            daily_bars.total_dates,
            daily_bars.last_update_time,
            getattr(daily_bars, "store_name", ""),
        )
    except Exception:  # pragma: no cover - 数据层未就绪
        return ()


#: 因子面板缓存（键：选池规格 + 因子集 + 信号日 + 持仓 + 数据指纹）。
#: 值为 ``_ml_panel.PanelCacheEntry``：面板本身 + 它构建时对应选股池窗口，
#: 这样恢复面板时不会把某个窗口的选股池错配给另一个信号日。
#: 只保留最近 4 个面板：单个面板约 2000 只 × 80 天 × 45 列 ≈ 55MB，
#: 上限 4 份把常驻内存压在 ~220MB。命中场景：同一进程内重复回测、
#: 以及归因回放反复请求同一面板。
_PANEL_CACHE: dict[tuple[Any, ...], Any] = {}
_PANEL_CACHE_MAX = 4

#: 未来收盘收益标签缓存（键：面板键 + 训练历史范围 + 标签前瞻期）。
#: 缓存 date、asset 和收益标签三列，训练特征从当前面板拼回。
#: 避免为每个因子集在缓存中保留一份大面板。
_LABEL_CACHE: dict[tuple[Any, ...], pl.DataFrame] = {}
_LABEL_CACHE_MAX = 6

#: 归因用的模型缓存（按训练参数 + 因子集 + 截面日 + 持仓键控）
_EXPLAIN_MODEL_CACHE: dict[tuple[Any, ...], tuple[object, str]] = {}

#: 归因用的截面缓存（只保留当前这一条：约 2000 行、1MB）
_EXPLAIN_CROSS_SECTION_CACHE: dict[tuple[Any, ...], pl.DataFrame] = {}


def _parse_custom_assets(config: dict[str, Any]) -> list[str] | None:
    """Extract custom assets through the shared strategy/config parser."""
    from quantide.service.shadow_support import config_symbols

    items = config_symbols(config, include_universe=True)
    return items or None


def _coerce_date(
    dt: datetime.date | datetime.datetime | str | None,
) -> datetime.date | None:
    """Convert date/datetime/ISO-string into ``datetime.date``."""
    if dt is None:
        return None
    if isinstance(dt, datetime.datetime):
        return dt.date()
    if isinstance(dt, datetime.date):
        return dt
    if isinstance(dt, str):
        s = dt.strip()
        if not s:
            return None
        return datetime.date.fromisoformat(s[:10])
    return None


def _future_return_horizon(config: dict[str, Any], default: int = 3) -> int:
    """Resolve the model label horizon without treating it as an exit rule."""
    raw = config.get("future_return_horizon")
    if raw is None:
        raw = config.get("horizon", default)
    return max(1, int(raw))


def _ensure_data_connected() -> bool:
    """Connect local daily_bars/calendar/stock_list if not yet initialized."""
    if getattr(daily_bars, "_initialized", False):
        return True
    default_home = Path(get_data_home())
    cal_path = default_home / "data" / "calendar.parquet"
    bars_path = default_home / "data" / "bars" / "daily"
    stocks_path = default_home / "data" / "stock_list.parquet"
    basic_path = default_home / "data" / "daily_basic.parquet"
    if not cal_path.exists() or not bars_path.exists():
        return False
    try:
        calendar.load(cal_path)
        if stocks_path.exists():
            stock_list.load(stocks_path)
        daily_bars.connect(bars_path, cal_path)
        if basic_path.exists():
            daily_basic.load(basic_path)
        return True
    except Exception:
        return False


def _resolve_stock_name(asset: str) -> str:
    """Resolve human-readable stock name with fallback to asset code."""
    try:
        if stock_list.size > 0:
            name = stock_list.get_name(asset)
            if name:
                return str(name)
    except Exception:
        pass
    return asset


def _fit_lightgbm(x_train: np.ndarray, y_train: np.ndarray, *, seed: int = 42) -> object:
    min_child = max(5, min(20, len(x_train) // 10))
    model = lgb.LGBMRegressor(
        n_estimators=50,
        max_depth=4,
        num_leaves=15,
        learning_rate=0.05,
        min_child_samples=min_child,
        subsample_for_bin=5000,
        random_state=int(seed),
        verbosity=-1,
        n_jobs=1,
    )
    model.fit(x_train, y_train)
    return model


def _fit_ridge(x_train: np.ndarray, y_train: np.ndarray) -> np.ndarray:
    reg = 10.0 * np.eye(x_train.shape[1], dtype=np.float64)
    return np.linalg.solve(x_train.T @ x_train + reg, x_train.T @ y_train)


def _fit_ml_model(
    hist_df: pl.DataFrame,
    train_window: int = 45,
    horizon: int = 3,
    use_lightgbm: bool = True,
    feature_cols: list[str] | None = None,
    label_cache_key: tuple[Any, ...] | None = None,
    label_kind: str = "raw_return",
    seed: int = 42,
) -> tuple[object | None, str]:
    """Train the ranking model strictly on leak-free historical samples.

    The target is the future ``horizon``-trading-day close return computed from
    ``hist_df``. The caller MUST still filter the training frame strictly before
    the signal date; this function does not define or implement an exit rule.

    Args:
        hist_df: 截至信号日的标准化特征面板。
        train_window: 训练窗口（交易日）。
        horizon: future close-return label's forward trading-day count.
        use_lightgbm: True 用 LightGBM，False 用岭回归。
        feature_cols: 参与训练的因子；为空表示全部因子。
        label_cache_key: 稳定的面板内容键；相同训练历史的标签可跨训练复用。
        seed: 模型训练与重放使用的共享随机种子。

    Returns:
        tuple: (模型, 引擎名)。
    """
    model, engine, _provenance = _fit_ml_model_with_provenance(
        hist_df,
        train_window=train_window,
        horizon=horizon,
        use_lightgbm=use_lightgbm,
        feature_cols=feature_cols,
        label_cache_key=label_cache_key,
        label_kind=label_kind,
        seed=seed,
    )
    return model, engine


def _score_cross_section(
    pred_df: pl.DataFrame,
    model: object | None,
    model_engine: str,
    feature_cols: Sequence[str] | None = None,
) -> np.ndarray:
    """预测目标日截面的模型得分（截面 z-score，不含任何手工先验）。"""
    cols = feature_cols or all_factor_ids("1d")
    if pred_df.is_empty():
        return np.array([], dtype=np.float64)

    z_cols = [f"{c}_z" for c in cols]
    x_pred = pred_df.select(z_cols).fill_null(0.0).fill_nan(0.0).to_numpy().astype(np.float64)

    if model is None:
        raise RuntimeError("模型不可用，无法计算截面得分")

    predict = getattr(model, "predict", None)
    if model_engine == "LightGBM" and callable(predict):
        raw_pred = np.asarray(predict(x_pred), dtype=np.float64)
        return _zscore_1d(raw_pred) if len(x_pred) > 1 else raw_pred

    if isinstance(model, np.ndarray):
        ridge_pred = x_pred @ model
        return _zscore_1d(ridge_pred) if len(x_pred) > 1 else ridge_pred

    raise RuntimeError(f"未知的模型引擎: {model_engine}")


def _describe_signal_reason(row: dict[str, Any]) -> str:
    """Build a concise 3-part explanation string for the selected stock."""
    parts: list[str] = []

    rs20 = float(row.get("rs_board_20d") or 0.0)
    _append_price_action_reasons(row, rs20, parts)

    return " | ".join(parts)


def _format_candidate_rows(
    scored_df: pl.DataFrame,
    target_date: datetime.date,
    model_engine: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Format top-N scored rows into UI & strategy selection dicts."""
    if scored_df.is_empty():
        return []

    # Eligibility is applied before ranking and ``limit`` is only an upper
    # bound.  An all-ineligible cross-section must not be repopulated with
    # locked-at-limit names just to fill top_k.
    eligibility = pl.lit(True)
    if "volume" in scored_df.columns:
        eligibility = eligibility & (pl.col("volume").fill_null(0) > 0)
    if "up_limit" in scored_df.columns:
        eligibility = eligibility & ~(
            (pl.col("up_limit") > 0) & (pl.col("close") >= pl.col("up_limit") * 0.999)
        )
    if "_eligible" in scored_df.columns:
        eligibility = eligibility & pl.col("_eligible").fill_null(False)
    elif "is_st" in scored_df.columns:
        eligibility = eligibility & ~pl.col("is_st").fill_null(False)
    tradable = scored_df.filter(eligibility)

    ranked = tradable.sort(["ml_score", "asset"], descending=[True, False]).head(limit)
    date_str = target_date.isoformat()

    results: list[dict[str, Any]] = []
    _append_ranked_candidates(ranked, results, date_str, model_engine)
    return results


def _stable_universe_rank(asset: str, mode: str, seed: int = 42) -> str:
    """返回资产的稳定随机序（跨进程、跨回测/仿真/实盘一致）。

    随机抽样只依赖 ``universe_seed`` 与证券代码，不使用 Python ``hash()``，
    因此不会随进程或调仓日变化。
    """
    key = f"{int(seed)}:{asset}" if mode == "random_sample" else f"{mode}:{asset}"
    return hashlib.blake2b(key.encode(), digest_size=8).hexdigest()


def _cap_universe(
    cap: pl.DataFrame,
    universe_size: int,
    holdings: list[str] | None,
    mode: str,
    seed: int = 42,
) -> list[str]:
    """按稳定哈希把可选池精确裁剪到 universe_size（持仓优先保留）。"""
    assets = sorted(cap["asset"].unique().to_list())
    if universe_size > 0 and len(assets) > universe_size:
        held = [a for a in (holdings or []) if a in set(assets)]
        ranked = sorted(
            [a for a in assets if a not in set(held)],
            key=lambda asset: _stable_universe_rank(asset, mode, seed),
        )
        picked = held + ranked[: max(0, universe_size - len(held))]
        cap = cap.filter(pl.col("asset").is_in(picked))
    return sorted(cap["asset"].unique().to_list())


def _pit_on_date(
    bars_df: pl.DataFrame,
    target_date: datetime.date,
    universe_filter: UniverseFilterConfig | None,
    fill_timing: str,
) -> tuple[pl.DataFrame, Any]:
    on_date = bars_df.filter(pl.col("date") <= target_date)
    if on_date.filter(pl.col("date") == target_date).is_empty():
        return on_date.head(0), None
    pit = filter_universe_for_date(
        on_date,
        target_date,
        universe_filter or UniverseFilterConfig(max_universe_size=None, min_listing_days=0),
        fill_timing=fill_timing,
        status_frame=load_st_status_frame(),
        stock_meta=stock_list.data if stock_list.size > 0 else None,
    )
    current = on_date.filter(pl.col("date") == target_date)
    return (
        current.filter(pl.col("asset").is_in(pit.assets)) if pit.assets else current.head(0),
        pit,
    )


@dataclass(frozen=True)
class _PitRequest:
    """One point-in-time universe request, bundled to keep the selector small."""

    target_date: datetime.date
    universe_size: int
    mode: str
    trim_pct: float
    holdings: list[str] | None
    index_codes: list[str] | None
    exclude_st: bool
    seed: int
    diagnostics: dict[str, Any] | None


def _select_from_pit(
    bars_df: pl.DataFrame,
    on_date: pl.DataFrame,
    raw_on_date: pl.DataFrame,
    request: _PitRequest,
) -> list[str]:
    """Apply one universe mode to the already PIT-filtered cross-section."""
    mode, size = request.mode, request.universe_size
    holdings, seed, exclude_st = request.holdings, request.seed, request.exclude_st
    if mode == "index_pit":
        # The full union of the selected indices is the requested pool: neither a
        # random seed nor ``universe_size`` truncation applies. A missing snapshot
        # raises ``IndexPitUnavailableError`` instead of degrading to another pool.
        pool = _require_index_pit_universe(
            request.target_date, request.index_codes, request.diagnostics
        )
        cap = _eligible_universe(
            on_date.filter(pl.col("asset").is_in(sorted(pool))), False, exclude_st=exclude_st
        )
        return sorted(cap["asset"].unique().to_list())
    if mode == "random_sample":
        eligible = _eligible_universe(on_date, True, exclude_st=exclude_st)
        if eligible.is_empty():
            return []
        return _cap_universe(eligible, size, holdings, mode, seed)
    if mode == "market_cap_trim" and "total_mv" in on_date.columns:
        trimmed = _trim_market_cap(raw_on_date, request.trim_pct, exclude_st=exclude_st)
        if trimmed is not None:
            trimmed = trimmed.filter(pl.col("asset").is_in(on_date["asset"].to_list()))
            return _cap_universe(trimmed, size, holdings, mode, seed)
    eligible = _eligible_universe(on_date, True, exclude_st=exclude_st)
    if eligible.is_empty():
        return []
    return _liquidity_universe(bars_df, eligible, size)


def _filter_universe(
    bars_df: pl.DataFrame,
    target_date: datetime.date,
    universe_size: int,
    mode: str = "market_cap_trim",
    trim_pct: float = 0.05,
    holdings: list[str] | None = None,
    index_codes: list[str] | None = None,
    universe_filter: UniverseFilterConfig | None = None,
    fill_timing: str = "auction_close",
    diagnostics: dict[str, Any] | None = None,
    seed: int = 42,
) -> list[str]:
    """Select a tradable point-in-time pool, retaining eligible held securities."""
    universe_filter = universe_filter_for_mode(universe_filter, mode)
    raw_on_date = bars_df.filter(pl.col("date") == target_date)
    on_date, pit = _pit_on_date(bars_df, target_date, universe_filter, fill_timing)
    if diagnostics is not None and pit is not None:
        diagnostics[target_date.isoformat()] = pit.as_dict()
    if on_date.is_empty():
        # An empty cross-section must not mask a missing index snapshot: the
        # configured pool is still invalid, and the caller must see that failure.
        if mode == "index_pit":
            _require_index_pit_universe(target_date, index_codes, diagnostics)
        return []
    request = _PitRequest(
        target_date=target_date,
        universe_size=universe_size,
        mode=mode,
        trim_pct=trim_pct,
        holdings=holdings,
        index_codes=index_codes,
        exclude_st=universe_filter.exclude_st if universe_filter is not None else True,
        seed=seed,
        diagnostics=diagnostics,
    )
    return _select_from_pit(bars_df, on_date, raw_on_date, request)


def _filter_liquid_universe(
    bars_df: pl.DataFrame,
    target_date: datetime.date,
    universe_size: int,
) -> list[str]:
    """Backward-compatible liquidity-only universe filter."""
    return _filter_universe(bars_df, target_date, universe_size, mode="liquidity")


def _drop_st_names(frame: pl.DataFrame) -> pl.DataFrame:
    if frame.is_empty() or stock_list.size == 0:
        return frame
    if "name" not in stock_list.data.columns:
        return frame
    try:
        st_names = set(
            stock_list.data.filter(
                pl.col("name").str.to_uppercase().str.contains("ST")
                | pl.col("name").str.contains("退")
            )["asset"].to_list()
        )
        if st_names:
            return frame.filter(~pl.col("asset").is_in(st_names))
    except Exception:
        pass
    return frame


def _liquidity_universe(
    bars_df: pl.DataFrame, eligible: pl.DataFrame, universe_size: int
) -> list[str]:
    """Rank eligible securities by their trailing mean traded amount."""
    cols = set(bars_df.columns)
    assets = eligible["asset"].unique().to_list()
    if universe_size <= 0 or len(assets) <= universe_size:
        return sorted(assets)

    recent_dates = bars_df["date"].unique().sort().tail(20).to_list()
    amt_expr = pl.col("amount") if "amount" in cols else (pl.col("volume") * pl.col("close"))
    top_liquid = (
        bars_df.filter(pl.col("date").is_in(recent_dates) & pl.col("asset").is_in(assets))
        .group_by("asset")
        .agg(amt_expr.mean().alias("avg_amt"))
        .sort(["avg_amt", "asset"], descending=[True, False])
        .head(universe_size)
    )
    return top_liquid["asset"].to_list()


def _eligible_universe(
    frame: pl.DataFrame, require_close: bool, *, exclude_st: bool = True
) -> pl.DataFrame:
    """Exclude suspended securities and ST names only when the contract says so."""
    condition = pl.col("volume") > 0
    if require_close:
        condition = condition & (pl.col("close") > 0)
    if exclude_st and "is_st" in frame.columns:
        condition = condition & ~pl.col("is_st").fill_null(False)
    return frame.filter(condition)


def _trim_market_cap(
    on_date: pl.DataFrame, trim_pct: float, *, exclude_st: bool = True
) -> pl.DataFrame | None:
    """Trim an exact number from both cap tails before tradability filtering."""
    cap = on_date.filter(
        (pl.col("close") > 0) & pl.col("total_mv").is_not_null() & (pl.col("total_mv") > 0)
    )
    if cap.is_empty():
        return None
    cap = cap.sort(["total_mv", "asset"])
    n_trim = int(cap.height * trim_pct)
    if n_trim > 0:
        cap = cap.slice(n_trim, max(0, cap.height - 2 * n_trim))
    return _eligible_universe(cap, False, exclude_st=exclude_st)
