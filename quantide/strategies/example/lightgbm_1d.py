"""A-share ML momentum/reversal example strategy."""

from __future__ import annotations

import datetime
import hashlib
import importlib
import pickle
from collections.abc import Mapping
from typing import Any, cast

import polars as pl

from quantide.core.enums import FrameType
from quantide.core.ports.broker import StrategyBroker
from quantide.core.strategy import BaseStrategy
from quantide.data.datasets.schema import DatasetId
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.daily_basic import daily_basic
from quantide.data.models.stocks import stock_list
from quantide.factors.alpha import (
    FACTOR_VERSION,
    standardize_features,
)
from quantide.factors.catalog import resolve_feature_selection
from quantide.factors.registry import all_factor_ids, catalog_version, compute_feature_panel
from quantide.factors.universe import UniverseFilterConfig
from quantide.service.backtest_options import resolve_execution as _resolve_execution
from quantide.service.backtest_options import resolve_fill_mode as _resolve_fill_mode
from quantide.service.model_store import ModelArtifact, model_key, model_store
from quantide.strategies.example import _ml_panel, _ml_support
from quantide.strategies.example._ml_explanation import MLExplanation
from quantide.strategies.example._ml_observability import (
    clear_last_provenance,
    extract_saved_provenance,
    resolve_decision_full_ranking,
    strategy_provenance,
    take_last_provenance,
)
from quantide.strategies.example._ml_rank import MLRank
from quantide.strategies.example._ml_rebalance import MLRebalance
from quantide.strategies.example._ml_selection import SelectionOptions
from quantide.strategies.example._ml_support import (  # noqa: F401
    _EXPLAIN_CROSS_SECTION_CACHE,
    _EXPLAIN_MODEL_CACHE,
    _HAS_LIGHTGBM,
    _INDEX_POOL_CACHE,
    _LABEL_CACHE,
    _LABEL_CACHE_MAX,
    _PANEL_CACHE,
    LABEL_KINDS,
    UNIVERSE_MODES,
    InsufficientTrainingDataError,
    _attach_historical_eligibility,
    _bars_fingerprint,
    _cap_universe,
    _coerce_date,
    _describe_kline_pattern,
    _describe_moving_average_signal,
    _describe_signal_reason,
    _ensure_data_connected,
    _filter_liquid_universe,
    _fit_ml_model,
    _fit_ml_model_with_provenance,
    _format_candidate_rows,
    _future_return_horizon,
    _index_pit_universe,
    _parse_custom_assets,
    _pipeline_version,
    _ranked_prediction_result,
    _resolve_explanation_training_windows,
    _resolve_stock_name,
    _retrain_replay_model,
    _score_cross_section,
    _stable_universe_rank,
    _training_return_labels,
    compute_future_close_return_labels,
    lgb,
    universe_filter_for_mode,
)


def _filter_universe(*args: Any, **kwargs: Any) -> list[str]:
    """Resolve through the live support module so discovery reloads stay coherent."""
    support = importlib.import_module("quantide.strategies.example._ml_support")
    return list(support._filter_universe(*args, **kwargs))


def _cache_backtest_feature_panel(
    self: LightGBM1DStrategy,
    raw_panel: pl.DataFrame,
    signal_date: datetime.date,
    panel_key: tuple[Any, ...],
) -> None:
    """Compute and cache the normalized feature panel for the backtest window."""
    stock_meta = stock_list.data if stock_list.size > 0 else None
    feat_panel = compute_feature_panel(
        raw_panel, self.selected_features, stock_meta=stock_meta, interval=self.bar_interval
    )
    panel = _attach_historical_eligibility(
        self,
        standardize_features(
            feat_panel, self.selected_features or all_factor_ids(self.bar_interval)
        ),
    )
    self._panel_identity_token = _ml_support._panel_identity(self)
    _ml_panel.remember_panel(self, panel, signal_date, self._universe_assets)
    is_live = getattr(self.broker, "_bt_start", None) is None
    if not is_live:
        _ml_panel.store_panel_entry(self, panel, panel_key, signal_date)


PIPELINE_VERSION = _pipeline_version(__file__)


class LightGBM1DStrategy(MLRank, MLRebalance, MLExplanation, BaseStrategy):
    """把选定的因子交给机器学习模型训练，按预测分数排序选出当日股票。"""

    #: User-visible name.  The class name stays ``LightGBM1DStrategy``
    #: on purpose: it is a persisted identifier (``strategy_info.name`` cache
    #: rows, runtime specs, preset ``strategy_id``, ModelStore keys, CLI and
    #: docs).  A rename without a migration - explicitly out of scope - would
    #: leave existing rows unloadable, so only the display name and the period
    #: label are localized.
    DISPLAY_NAME = "机器学习选股"
    STRATEGY_ID = "LightGBM1DStrategy"
    _pipeline_version = PIPELINE_VERSION
    VERSION = "v1.0.0"
    BAR_INTERVAL = "1d"
    #: Datasets this strategy cannot run without (FR-5307 / AC-5313): the
    #: minimum daily bars and the security master.  ST, limit and adjustment
    #: fields live on the daily rows; legacy aux datasets stay optional.
    REQUIRED_DATASETS: tuple[DatasetId, ...] = ("bars:1d", "security_list")
    #: 声明本策略支持逐次预测归因（web 层据此动态加载 SHAP 面板）
    ATTRIBUTION = "shap"
    #: 声明回测向导应展示“选择因子”步骤。
    SUPPORTS_FEATURE_SELECTION = True
    #: History sessions the local replay must sign before the window (R-09):
    #: the default ``train_window`` (45) plus the ~35-session factor warm-up.
    #: The replay refuses a shorter store instead of silently truncating it.
    WARMUP_SESSIONS = 80
    PARAMS: dict[str, Any] = {
        "top_k": 5,
        "universe_size": 2000,
        "universe_mode": "market_cap_trim",
        "universe_seed": 42,
        "market_cap_trim_pct": 0.05,
        "universe_rebalance_days": 20,
        "train_window": 45,
        "future_return_horizon": 3,
        "label_kind": "raw_return",
        "retrain_days": 5,
        "bar_interval": "1d",
        "fill_mode": "next_open",
        "slippage": 0.001,
        "index_pool_codes": ["000300.SH", "000905.SH", "000852.SH"],
        "exclude_st": True,
        "min_listing_days": 60,
        "exclude_suspended": True,
        "exclude_limit_locked_on_close": True,
    }
    params = PARAMS

    @staticmethod
    def default_config() -> dict[str, Any]:
        """Return default strategy parameters."""
        return dict(LightGBM1DStrategy.PARAMS)

    def __init__(self, broker: StrategyBroker, config: dict[str, Any] | None = None) -> None:
        merged = {**self.default_config(), **(config or {})}
        if config and "future_return_horizon" not in config and "horizon" in config:
            merged["future_return_horizon"] = config["horizon"]
        super().__init__(broker, merged)
        self._apply_config(config)
        self._init_ranking_state()

    def _apply_config(self, config: dict[str, Any] | None) -> None:
        """Resolve every configurable attribute once, with the documented range."""
        self.bar_interval = str(self.config.get("bar_interval") or self.BAR_INTERVAL)
        self.top_k = max(1, int(self.config.get("top_k", 5)))
        self.universe_size = max(self.top_k, int(self.config.get("universe_size", 2000)))
        self.universe_mode = str(self.config.get("universe_mode", "market_cap_trim")).strip()
        if self.universe_mode not in UNIVERSE_MODES:
            raise ValueError(
                f"不支持的股票池模式: {self.universe_mode}；"
                f"可选 {', '.join(sorted(UNIVERSE_MODES))}"
            )
        self.universe_seed = int(self.config.get("universe_seed", 42))
        raw_codes = self.config.get("index_pool_codes")
        if raw_codes is None:
            raw_codes = ["000300.SH", "000905.SH", "000852.SH"]
        self.index_pool_codes = list(
            dict.fromkeys(str(code).strip() for code in raw_codes if str(code).strip())
        )
        if self.universe_mode == "index_pit" and not self.index_pool_codes:
            raise ValueError("按指数成分选池时请至少选择一个指数。")
        self.live_min_quote_coverage = float(self.config.get("live_min_quote_coverage", 0.90))
        self.market_cap_trim_pct = min(
            0.5,
            max(0.0, float(self.config.get("market_cap_trim_pct", 0.05))),
        )
        self.universe_rebalance_days = max(1, int(self.config.get("universe_rebalance_days", 20)))
        self.train_window = max(10, int(self.config.get("train_window", 45)))
        self.future_return_horizon = _future_return_horizon(config or self.config)
        self.label_kind = str(self.config.get("label_kind", "raw_return")).strip()
        if self.label_kind not in LABEL_KINDS:
            raise ValueError(f"不支持的 label_kind: {self.label_kind}")
        self.seed = int(self.config.get("seed", 42))
        self.retrain_days = max(1, int(self.config.get("retrain_days", 5)))
        #: Millionaire 的机器学习策略固定使用 LightGBM，不开放用户开关。
        self.use_lightgbm = True
        self.selected_features: list[str] = resolve_feature_selection(
            self.config.get("features"), self.bar_interval
        )
        self.custom_assets = _parse_custom_assets(self.config)
        filter_values = dict(self.config)
        if isinstance(self.config.get("universe_filter"), dict):
            filter_values.update(self.config["universe_filter"])
        self.universe_filter = universe_filter_for_mode(
            UniverseFilterConfig.from_mapping(filter_values, max_universe_size=None),
            self.universe_mode,
        )
        self.execution = _resolve_execution(config, type(self))
        self.fill_mode = self.execution.mode
        #: 选池过滤器只需要区分「当日收盘可见」与「次日开盘可见」。
        self.fill_timing = "close" if self.fill_mode == "cheat_on_close" else "next_open"
        #: 影子实例启动时只加载模型，回放缺失的次日开盘决策时可重建独立版本。
        self._shadow_mode = bool(self.config.get("_shadow_mode", False))

    def _init_ranking_state(self) -> None:
        """Reset every per-run field so a new instance never inherits old state."""
        self._model: object | None = None
        self._model_ref: str = ""
        self._loaded_model_hash = ""
        self._model_engine: str = "LightGBM" if self.use_lightgbm else "Prior-Ridge"
        #: 模型持久化键（策略名 + 模型相关配置哈希），回测/仿真/实盘共用
        self._model_key = model_key(
            self.__class__.__name__,
            {
                **self.config,
                "factor_catalog_version": catalog_version(),
                "pipeline_version": PIPELINE_VERSION,
                "seed": self.seed,
                "symbols": self.custom_assets,
                "universe_filter": self.universe_filter.as_dict(),
            },
        )
        self._model_train_end: datetime.date | None = None
        self._model_effective_from: datetime.date | None = None
        self._model_pending: bool = False
        self._model_due_logged: datetime.date | None = None
        #: 归因用：回测期间的每日持仓快照（日期 → 资产 → 股数）
        self._positions_by_date: dict[datetime.date, dict[str, float]] = {}
        #: 重训计数按「交易日」推进（实盘每 2 秒一次 on_bar 不应算作一天）
        self._days_since_train: int = 0
        self._last_train_day: datetime.date | None = None
        #: 已执行决策的信号日（实盘按日去重，避免重复下单）
        self._last_executed_signal_date: datetime.date | None = None
        #: Data actually used by the ranking call (last bar date), for truthful
        #: ``data_cutoff``; ``None`` means "unknown, do not pretend".
        self._rank_data_cutoff: datetime.date | None = None
        #: Outcome of the *current* ``on_bar`` call.  Reset on every call and set
        #: only when the strategy actually attempted a decision, so a signal
        #: record can never reuse an earlier call's ranking.
        self._decision: dict[str, Any] | None = None
        #: Why the current call could not decide yet (``""`` when it could).
        self._decision_waiting_on: str = ""
        #: 实盘行情缺失标志（置 True 时本次 on_bar 不交易，下次重试）
        self._data_missing: bool = False
        self._last_data_missing_log: datetime.date | None = None
        self._cached_norm_panel: pl.DataFrame | None = None
        self._panel_start: datetime.date | None = None
        self._panel_end: datetime.date | None = None
        self._panel_identity_token: tuple[Any, ...] | None = None
        #: 选股池按 universe_rebalance_days 复用；窗口内每日刷新的是特征面板。
        self._universe_start: datetime.date | None = None
        self._universe_end: datetime.date | None = None
        self._universe_assets: list[str] | None = None
        self._universe_diagnostics: dict[str, Any] = {}
        #: Which matured samples the current model was actually fitted on.
        self._model_provenance: dict[str, Any] = {}
        #: Whole scored cross-section of the last ranking call (not just top-K).
        self._last_full_ranking: list[dict[str, Any]] = []

    async def init(self) -> None:
        """Initialize strategy state and log configuration."""
        self.log(
            f"LightGBM1DStrategy Initialized: top_k={self.top_k}, "
            f"universe_size={self.universe_size}, "
            f"universe_mode={self.universe_mode}, "
            f"universe_seed={self.universe_seed}, "
            f"market_cap_trim_pct={self.market_cap_trim_pct}, "
            f"train_window={self.train_window}, "
            f"future_return_horizon={self.future_return_horizon}, "
            f"label_kind={self.label_kind}, "
            f"use_lightgbm={self.use_lightgbm}, "
        )
        if self._is_live_mode():
            try:
                if self._shadow_mode:
                    self._load_model_from_store(datetime.date.today())
                else:
                    self._ensure_live_model(datetime.date.today())
            except Exception as exc:  # pragma: no cover - 数据未就绪时保持 pending
                self._model_pending = True
                self.log(f"模型加载/初始化失败，等待后台重训: {exc}", level="WARNING")

    def _is_live_mode(self) -> bool:
        return getattr(self.broker, "_bt_start", None) is None

    def _model_usable(
        self, meta: ModelArtifact, day: datetime.date | None
    ) -> tuple[datetime.date, datetime.date] | None:
        """Return ``(effective_from, train_end)`` for a loadable artifact, else ``None``.

        An artifact is rejected when its key/pipeline version no longer matches,
        when the fixed-LightGBM strategy would adopt a stored Prior-Ridge model
        (R6), when a date is malformed, or when it is not yet effective on ``day``.
        """
        if meta.model_key != self._model_key:
            return None
        if meta.pipeline_version and meta.pipeline_version != PIPELINE_VERSION:
            return None
        if self.use_lightgbm and str(meta.engine or "") == "Prior-Ridge":
            self.log(
                "拒绝加载 Prior-Ridge 旧模型：策略固定使用 LightGBM，等待后台重训",
                level="WARNING",
            )
            return None
        try:
            effective = datetime.date.fromisoformat(str(meta.effective_from))
            train_end = datetime.date.fromisoformat(str(meta.train_end))
        except Exception:
            return None
        if day is not None and (effective > day or train_end > day):
            return None
        return effective, train_end

    def _load_model_from_store(
        self, day: datetime.date | None = None, model_ref: str | None = None
    ) -> bool:
        """加载最新或指定不可变模型；只接受 effective_from <= day 的版本。"""
        ref = model_ref or str(self.config.get("_model_ref") or "") or None
        model, meta = model_store.load_ref(ref) if ref else model_store.load(self._model_key)
        usable = self._model_usable(meta, day) if model is not None and meta is not None else None
        if model is None or meta is None or usable is None:
            self._model_pending = True
            return False
        effective, train_end = usable
        self._model = model
        self._model_ref = str((meta.extra or {}).get("model_ref") or "")
        self._loaded_model_hash = meta.model_hash
        self._model_engine = meta.engine or self._model_engine
        self._model_train_end = train_end
        self._model_effective_from = effective
        self._model_provenance = extract_saved_provenance(meta.extra)
        self._model_pending = False
        return True

    def _model_due(self, day: datetime.date) -> bool:
        if self._model is None or self._model_train_end is None:
            return True
        try:
            elapsed = calendar.count_trading_days(self._model_train_end, day) - 1
        except Exception:
            return False
        return elapsed >= self.retrain_days

    def provenance(self) -> dict[str, Any]:
        """Report the model identity and the matured samples it was fitted on."""
        return strategy_provenance(self)

    def _save_model_artifact(
        self,
        model: object | None,
        engine: str,
        training_frame: pl.DataFrame,
        *,
        effective_from: datetime.date,
        provenance: Mapping[str, Any] | None = None,
        version_only: bool = False,
    ) -> None:
        if model is None or training_frame is None or training_frame.is_empty():
            return
        try:
            train_end = training_frame["date"].max()
            if isinstance(train_end, datetime.datetime):
                train_end = train_end.date()
            if not isinstance(train_end, datetime.date):
                return
            model_hash = hashlib.sha1(pickle.dumps(model)).hexdigest()[:16]
            meta = ModelArtifact(
                model_key=self._model_key,
                strategy_name=self.__class__.__name__,
                config_hash=self._model_key.rsplit("-", 1)[-1],
                train_end=train_end.isoformat(),
                effective_from=effective_from.isoformat(),
                engine=engine,
                feature_version=FACTOR_VERSION,
                pipeline_version=PIPELINE_VERSION,
                model_hash=model_hash,
                data_fingerprint=str(_bars_fingerprint()),
                metrics={},
                extra={
                    "retrain_days": self.retrain_days,
                    "future_return_horizon": self.future_return_horizon,
                    "label_kind": self.label_kind,
                    "train_window": self.train_window,
                    "seed": self.seed,
                    **dict(provenance if provenance is not None else self._model_provenance),
                },
            )
            is_research = getattr(self.broker, "_bt_start", None) is not None
            saved = (
                model_store.save_version(key=self._model_key, model=model, metadata=meta)
                if is_research or version_only
                else model_store.save(key=self._model_key, model=model, metadata=meta)
            )
            self._model_ref = str((saved.extra or {}).get("model_ref") or "")
            self._loaded_model_hash = saved.model_hash
            self._model_train_end = train_end
            self._model_effective_from = effective_from
            self._model_provenance = dict(
                provenance if provenance is not None else self._model_provenance
            )
        except Exception as exc:  # pragma: no cover - 持久化失败不应中断策略
            self.log(f"模型落盘失败: {exc}", level="WARNING")

    def prepare_replay_model(self, day: datetime.date) -> bool:
        """Rebuild a missing closing model without moving the current model pointer."""
        self._model = None
        self._model_ref = ""
        self._loaded_model_hash = ""
        if self._load_model_from_store(day):
            return True
        if self.config.get("_model_ref") or self.fill_mode != "next_open":
            return False
        self._invalidate_panel()
        trained = self._ensure_live_model(day, version_only=True)
        return trained and bool(self._model_ref) and self._model_effective_from == day

    def _ensure_live_model(self, day: datetime.date, *, version_only: bool = False) -> bool:
        """启动时加载模型；如缺失或过期，在启动阶段训练一次（不占决策窗口）。"""
        loaded = self._load_model_from_store(day)
        if loaded and not self._model_due(day):
            return True
        if not getattr(daily_bars, "_initialized", False):
            self._model_pending = True
            return False
        self._ensure_backtest_panel(day)
        panel = self._cached_norm_panel
        if panel is None or panel.is_empty():
            self._model_pending = True
            return False
        train_df = panel.filter(pl.col("date") < day)
        if train_df.is_empty():
            self._model_pending = True
            return False
        clear_last_provenance()
        try:
            model, engine = _fit_ml_model(
                train_df,
                train_window=self.train_window,
                horizon=self.future_return_horizon,
                use_lightgbm=self.use_lightgbm,
                feature_cols=self.selected_features or all_factor_ids(self.bar_interval),
                label_cache_key=self._panel_cache_key(day),
                label_kind=self.label_kind,
                seed=self.seed,
            )
        except InsufficientTrainingDataError as exc:
            self.log(f"模型训练数据不足: {exc}", level="WARNING")
            self._model_pending = self._model is None
            return False
        self._model_provenance = take_last_provenance()
        if model is None:
            self._model_pending = True
            return False
        self._model = model
        self._model_engine = engine
        self._save_model_artifact(
            model, engine, train_df, effective_from=day, version_only=version_only
        )
        self._model_pending = False
        # 启动阶段构建的面板只用于训练；收盘前 n 分钟的决策必须用最新 forming bar 重建。
        self._invalidate_panel()
        self.log(f"模型已就绪: train_end={self._model_train_end} effective={day} engine={engine}")
        return True

    def train_model_for_day(self, as_of: datetime.date) -> bool:
        """收盘后训练：使用截至 as_of 的数据，供下一交易日使用。"""
        try:
            next_day = calendar.shift(as_of, 1, FrameType.DAY)
        except Exception:
            next_day = as_of + datetime.timedelta(days=1)
        if not getattr(daily_bars, "_initialized", False):
            return False
        self._ensure_backtest_panel(next_day)
        panel = self._cached_norm_panel
        if panel is None or panel.is_empty():
            return False
        train_df = panel.filter(pl.col("date") <= as_of)
        if train_df.is_empty():
            return False
        clear_last_provenance()
        try:
            model, engine = _fit_ml_model(
                train_df,
                train_window=self.train_window,
                horizon=self.future_return_horizon,
                use_lightgbm=self.use_lightgbm,
                feature_cols=self.selected_features or all_factor_ids(self.bar_interval),
                label_cache_key=self._panel_cache_key(next_day),
                label_kind=self.label_kind,
                seed=self.seed,
            )
        except InsufficientTrainingDataError as exc:
            self.log(f"模型训练数据不足: {exc}", level="WARNING")
            return False
        self._model_provenance = take_last_provenance()
        if model is None:
            return False
        self._model = model
        self._model_engine = engine
        self._save_model_artifact(model, engine, train_df, effective_from=next_day)
        self._invalidate_panel()
        self.log(f"模型已重训: train_end={as_of} effective={next_day} engine={engine}")
        return True

    @classmethod
    def select_stocks(
        cls,
        as_of_date: datetime.date | datetime.datetime | str | None = None,
        config: dict[str, Any] | None = None,
        bars_df: pl.DataFrame | None = None,
    ) -> list[dict[str, Any]]:
        """Run alpha feature engineering and LightGBM ranking for ``as_of_date``.

        Args:
            as_of_date: Target signal date (None uses latest available date).
            config: Optional parameter overrides.
            bars_df: Optional pre-loaded daily bars DataFrame for testing/caching.

        Returns:
            List of top-K ranked stock dictionaries with scores and explanations.
        """
        cfg = {**cls.default_config(), **(config or {})}
        if config and "future_return_horizon" not in config and "horizon" in config:
            cfg["future_return_horizon"] = config["horizon"]
        options = SelectionOptions.from_config(cfg, config, as_of_date)
        if bars_df is None:
            bars_df = _load_selection_bars(options)
        if bars_df.is_empty():
            return []
        panel = bars_df.with_columns(pl.col("date").cast(pl.Date))
        if options.custom_assets:
            panel = panel.filter(pl.col("asset").is_in(options.custom_assets))
        if options.as_of is not None:
            panel = panel.filter(pl.col("date") <= options.as_of)
        if panel.is_empty():
            return []
        target_date = cast(datetime.date, panel["date"].max())
        if options.custom_assets:
            candidates = sorted(panel["asset"].unique().to_list())
        else:
            panel = daily_basic.attach(panel)
            filter_cfg = dict(cfg)
            if isinstance(cfg.get("universe_filter"), dict):
                filter_cfg.update(cfg["universe_filter"])
            candidates = _filter_universe(
                panel,
                target_date,
                options.universe_size,
                mode=options.universe_mode,
                trim_pct=options.trim_pct,
                index_codes=cfg.get("index_pool_codes"),
                universe_filter=universe_filter_for_mode(
                    UniverseFilterConfig.from_mapping(filter_cfg, max_universe_size=None),
                    options.universe_mode,
                ),
                fill_timing="close"
                if _resolve_fill_mode(config, cls) == "cheat_on_close"
                else "next_open",
                seed=int(cfg.get("universe_seed", 42)),
            )
        if not candidates:
            return []
        return _rank_selection_panel(
            panel.filter(pl.col("asset").is_in(candidates)),
            target_date,
            options,
            cfg.get("features"),
        )

    def _resolve_signal_date(self, tm: datetime.datetime) -> datetime.date:
        """Resolve the latest completed daily bar date visible at ``tm``."""
        cur_date = tm.date()
        if tm.time() <= datetime.time(9, 30):
            if calendar.day_frames is not None:
                return calendar.day_shift(cur_date, -1)
            return cur_date - datetime.timedelta(days=1)
        return cur_date

    def _held_assets(self, as_of: datetime.date | None = None) -> list[str]:
        """返回持仓的证券代码列表。

        Args:
            as_of: 持仓快照日期；给出时优先使用 ``_positions_by_date`` 中该日期
                （含之前最近一个交易日）的持仓，用于归因时还原回测当时的选股池。

        Returns:
            list[str]: 持仓代码（已排序）。
        """
        if as_of is not None and self._positions_by_date:
            eligible = [day for day in self._positions_by_date if day <= as_of]
            return sorted(self._positions_by_date[max(eligible)]) if eligible else []
        positions = getattr(self.broker, "positions", None) or {}
        held: list[str] = []
        for asset, position in positions.items():
            shares = float(getattr(position, "shares", 0) or 0)
            if shares > 0:
                held.append(str(asset))
        return sorted(held)

    def _should_retrain(self, day_key: datetime.date) -> bool:
        """判断是否需要重训模型。

        重训节奏按**交易日**推进：只有当信号日（或最后可用 bar 日）发生变化时
        计数才 +1。回测里每个 bar 对应一个交易日（每 5 个交易日重训一次）；
        实盘里 on_bar 每 2 秒调用一次，但信号日一天只变一次，
        因此实盘同样是每 5 个交易日重训一次。

        Args:
            day_key: 当前信号日（回测路径）或最后可用 bar 日（轻量路径）。

        Returns:
            bool: 是否需要重训。
        """
        if self._last_train_day != day_key:
            self._last_train_day = day_key
            self._days_since_train += 1
        return self._model is None or self._days_since_train >= self.retrain_days

    def _in_decision_window(self, tm: datetime.datetime) -> bool:
        """实盘/模拟盘的决策窗口：交易日收盘前 n 分钟之后（含盘后补算，D-47）。

        回测由 runner 决定触发时刻，不做限制。
        """
        if getattr(self.broker, "_bt_start", None) is not None:
            return True
        if self.fill_mode == "next_open":
            try:
                from quantide.service.execution_clock import execution_clock

                return execution_clock.phase(tm).name == "post_close"
            except Exception:
                from quantide.service.execution_clock import session_close_time

                return tm.time() >= session_close_time(day=tm.date())
        from quantide.service.execution_clock import (
            cheat_on_close_decision_time,
            session_close_time,
        )

        # 只允许在"收盘前 n 分钟"之后、收盘之前"启动"新决策；已开始的计算可以
        # 自然跑过 15:00，但收盘后重启/新进入的 on_bar 不再补交易。
        day = tm.date()
        decision_tm = cheat_on_close_decision_time(self.execution.lead_minutes, day=day)
        return decision_tm <= tm.time() < session_close_time(day=day)

    def _mark_retrained(self) -> None:
        """记录一次重训完成，重置交易日计数。"""
        self._days_since_train = 0

    def _panel_cache_key(self, signal_date: datetime.date) -> tuple[Any, ...]:
        """因子面板的缓存键（必须覆盖所有影响面板内容的要素）。"""
        bt_end = getattr(self.broker, "_bt_end", None)
        is_live = getattr(self.broker, "_bt_start", None) is None
        return (
            signal_date,
            self.train_window,
            self.universe_rebalance_days,
            _coerce_date(bt_end),
            self.universe_size,
            self.universe_mode,
            self.universe_seed,
            tuple(self.index_pool_codes),
            round(self.market_cap_trim_pct, 6),
            tuple(self.selected_features or all_factor_ids(self.bar_interval)),
            _ml_support._panel_identity(self),
            tuple(self._held_assets(signal_date)),
            tuple(self.custom_assets or ()),
            getattr(self, "_paper_pool_key", None),
            tuple(sorted(self.universe_filter.as_dict().items())),
            self.fill_timing,
            _bars_fingerprint(),
            "live" if is_live else "backtest",
        )

    def _panel_end_for(self, signal_date: datetime.date) -> datetime.date:
        """面板窗口结束信号日。"""
        bt_end_attr = getattr(self.broker, "_bt_end", None)
        bt_end_date = _coerce_date(bt_end_attr) or signal_date
        rebalance_end = calendar.shift(signal_date, self.universe_rebalance_days, FrameType.DAY)
        return max(signal_date, min(rebalance_end, bt_end_date))

    def _universe_window_end(self, signal_date: datetime.date) -> datetime.date:
        """选股池窗口的结束信号日（与回测结束日无关）。

        实盘没有 ``_bt_end``，若沿用面板窗口的截断，选股池会退化成每日重选；
        这里固定按 ``universe_rebalance_days`` 个交易日推进，使实盘与回测的
        换池节奏一致，同时预取仍会被行情视图因果截断。
        """
        rebalance_end = calendar.shift(signal_date, self.universe_rebalance_days, FrameType.DAY)
        return max(signal_date, rebalance_end)

    def _load_bars(
        self,
        start: datetime.date,
        end: datetime.date,
        assets: list[str] | None = None,
        *,
        include_forming_bar: bool = True,
    ) -> pl.DataFrame:
        """通过 broker 视图取日线；回测走 HistBarView，实盘走 LiveBarView。

        选股池构建必须用已完成 bar（``include_forming_bar=False``），否则
        当日 forming 行缺少 PIT 市值，会让 market_cap_trim 退化成全市场。
        """
        broker = self.broker
        if hasattr(broker, "get_bars_range"):
            try:
                return cast(
                    pl.DataFrame,
                    broker.get_bars_range(
                        assets,
                        start,
                        end,
                        adjust=None,
                        include_forming_bar=include_forming_bar,
                    ),
                )
            except TypeError:  # 兼容未实现该参数的 broker
                return cast(pl.DataFrame, broker.get_bars_range(assets, start, end, adjust=None))
        return daily_bars.get_bars_in_range(start, end, assets=assets, adjust=None, eager_mode=True)

    def _invalidate_panel(self) -> None:
        """Drop the in-memory feature panel; the universe window stays reusable."""
        self._cached_norm_panel = None
        self._panel_start = None
        self._panel_end = None

    def _panel_identity_matches(self) -> bool:
        """Whether the cached panel was built from the current factor versions."""
        return self._panel_identity_token == _ml_support._panel_identity(self)

    def _instance_panel_covers(self, signal_date: datetime.date) -> bool:
        """Whether the in-memory panel really reaches ``signal_date``.

        ``_panel_start <= signal_date <= _panel_end`` alone is not enough: a
        backtest prefetch is causally truncated at the running session, so the
        interval check must be paired with the panel's own last bar date.
        """
        return (
            self._cached_norm_panel is not None
            and self._panel_identity_matches()
            and _ml_panel.panel_covers(self._cached_norm_panel, signal_date)
        )

    def _restore_cached_panel(self, signal_date: datetime.date, panel_key: tuple[Any, ...]) -> bool:
        """Adopt a module-level cached panel when it reaches ``signal_date``."""
        entry = _PANEL_CACHE.get(panel_key)
        if entry is None or not _ml_panel.panel_covers(entry.panel, signal_date):
            return False
        self._panel_identity_token = _ml_support._panel_identity(self)
        _ml_panel.restore_panel_entry(self, entry, signal_date)
        return True

    def _rebuild_panel(self, signal_date: datetime.date, panel_key: tuple[Any, ...]) -> None:
        """Fetch, normalize and cache the panel for one signal date."""
        lookback = max(self.train_window + 35, 80)
        fetch_start = calendar.shift(signal_date, -lookback, FrameType.DAY)
        # The right edge is only a prefetch request: the backtest bar view cuts
        # it back to the signal instant, and live views append today's forming
        # bar.  ``_panel_end`` is set from the bars that actually arrive.
        fetch_end = self._panel_end_for(signal_date)
        universe_assets = _ml_panel.select_universe(self, signal_date)
        if universe_assets is None:
            self._cached_norm_panel = pl.DataFrame()
            return
        raw_panel = self._load_bars(fetch_start, fetch_end, assets=universe_assets)
        if not isinstance(raw_panel, pl.DataFrame) or raw_panel.is_empty():
            self._cached_norm_panel = pl.DataFrame()
            return
        _cache_backtest_feature_panel(self, raw_panel, signal_date, panel_key)

    def _ensure_backtest_panel(self, signal_date: datetime.date) -> None:
        """Pre-fetch and compute causal feature panel covering the backtest window.

        面板按内容键缓存（模块级），参数优化时同一选股池/因子集的面板可跨组合
        复用，避免每个组合重复抓取与计算因子。

        实盘时，LiveBarView 会把今日 forming bar 拼到面板末尾；训练/标签只用
        完成 bar（date < signal_date），forming bar 仅参与当日截面打分，避免
        用盘中价污染前瞻标签。

        选股池按 ``universe_rebalance_days`` 周期复用，特征面板则必须覆盖每个
        新的信号日：回测里预取窗口会被因果截断到当日，只有面板自身的最大日期
        能证明它不是过期数据。
        """
        if self._instance_panel_covers(signal_date):
            return
        panel_key = self._panel_cache_key(signal_date)
        if self._restore_cached_panel(signal_date, panel_key):
            return
        self._rebuild_panel(signal_date, panel_key)

    def _training_slice(self, panel: pl.DataFrame, signal_date: datetime.date) -> pl.DataFrame:
        """训练用面板：剔除今日 forming bar，避免用盘中价污染前瞻标签。"""
        if panel.is_empty():
            return panel
        return panel.filter(pl.col("date") < signal_date)

    # ---------------- 精确归因：回放回测的选池/训练节奏 ----------------

    def _pull_factor_frames(self, tm: datetime.datetime) -> list[pl.DataFrame]:
        """Pull factor frames."""
        assets = self.custom_assets or [str(self.config.get("symbol", "000001.SZ"))]
        frames: list[pl.DataFrame] = []
        lookback = max(self.train_window + 30, 65)
        for asset in assets:
            try:
                hist = self.get_bars(asset, lookback, tm, "1d")
            except Exception:
                continue
            if isinstance(hist, pl.DataFrame) and not hist.is_empty():
                if "asset" not in hist.columns:
                    hist = hist.with_columns(pl.lit(asset).alias("asset"))
                frames.append(hist)
        return frames

    async def on_bar(self, tm: datetime.datetime) -> None:
        """Rebalance to today's top-K selection.

        实盘/模拟盘每个交易日只决策一次：策略按**信号日**去重，
        避免运行时高频轮询导致重复下单。实盘在收盘前 n 分钟之后才决策
        （默认 n=3，即 14:57）；若 15:00 后仍在运行则继续算（不回退 T+1）。

        Today's top-K is the complete portfolio target: selected holdings are
        kept, every other available holding is fully sold, and every selected
        asset that was not held is bought.  The supervised forward-return
        horizon is unrelated to this execution policy.
        """
        self._data_missing = False
        # Never let an earlier call's outcome leak into this one.
        self._decision = None
        self._rank_data_cutoff = None
        self._decision_waiting_on = ""
        if not self._in_decision_window(tm):
            return
        signal_date = self._resolve_signal_date(tm)
        if self._last_executed_signal_date == signal_date:
            return
        self._last_full_ranking = []
        ranked, _, full_ranks = self._rank_for_bar(tm)
        if self._data_missing:
            # The slot is closed but data/model is not ready.  Publish a
            # retryable outcome; a later tick can upgrade it to ready/empty.
            # ``_data_missing`` stays set so the runtime data alarm reflects it.
            self._decision = {
                "signal_date": signal_date.isoformat(),
                "status": "awaiting_data",
                "candidates": [],
                "targets": [],
                "data_cutoff": self._cutoff_text(),
                "waiting_on": self._decision_waiting_on,
                "engine": self._model_engine,
                "model_ref": self._model_ref,
                "provenance": self.provenance(),
                "full_ranking": [],
            }
            return
        # Publish the selection this run actually computed, so the durable
        # signal record is never reconstructed from fills or re-run by a page.
        self._decision = {
            "signal_date": signal_date.isoformat(),
            "status": "ready" if ranked else "empty",
            "candidates": list(ranked),
            "targets": [str(item["asset"]) for item in ranked[: self.top_k]],
            "data_cutoff": self._cutoff_text(),
            "engine": self._model_engine,
            "model_ref": self._model_ref,
            "provenance": self.provenance(),
            "full_ranking": resolve_decision_full_ranking(
                self._last_full_ranking, ranked, full_ranks
            ),
        }
        self._last_executed_signal_date = signal_date

        current_positions = dict(self.broker.positions)

        if not ranked and not current_positions:
            return

        target_assets = {str(item["asset"]) for item in ranked[: self.top_k]}
        sold_assets = await self._sell_non_targets(current_positions, target_assets, tm)
        await self._buy_target_candidates(ranked, sold_assets, tm)

    def _cutoff_text(self) -> str:
        """Return the data actually visible to this decision, or ``""`` when unknown."""
        cutoff = getattr(self, "_rank_data_cutoff", None)
        return cutoff.isoformat() if isinstance(cutoff, datetime.date) else ""


def _load_selection_bars(options: SelectionOptions) -> pl.DataFrame:
    """Load only the lookback visible at the requested signal date."""
    if not _ensure_data_connected():
        return pl.DataFrame()
    store_end = (
        getattr(daily_bars, "max_date", None)
        or getattr(daily_bars, "end", None)
        or getattr(calendar, "end", None)
        or datetime.date(2024, 12, 31)
    )
    end = options.as_of or store_end
    if isinstance(store_end, datetime.date):
        end = min(end, store_end)
    frame = daily_bars.get_bars(
        n=max(options.train_window + 30, 75),
        end=end,
        assets=options.custom_assets,
        adjust=None,
        eager_mode=True,
    )
    assert isinstance(frame, pl.DataFrame)
    return frame


def _rank_selection_panel(
    panel: pl.DataFrame,
    target_date: datetime.date,
    options: SelectionOptions,
    selected_features: list[str] | None,
) -> list[dict[str, Any]]:
    """Compute, fit and rank a fixed candidate panel."""
    stock_meta = stock_list.data if stock_list.size > 0 else None
    features = resolve_feature_selection(selected_features, options.bar_interval) or all_factor_ids(
        options.bar_interval
    )
    normalized = standardize_features(
        compute_feature_panel(
            panel, features, stock_meta=stock_meta, interval=options.bar_interval
        ),
        features,
    )
    model, engine = _fit_ml_model(
        normalized,
        train_window=options.train_window,
        horizon=options.horizon,
        use_lightgbm=options.use_lightgbm,
        feature_cols=features,
        label_kind=options.label_kind,
        seed=options.seed,
    )
    cross = normalized.filter(pl.col("date") == target_date)
    if cross.is_empty():
        return []
    scores = _score_cross_section(cross, model, engine, features)
    scored = cross.with_columns(pl.Series("ml_score", scores))
    return _format_candidate_rows(scored, target_date, engine, options.top_k)
