"""Ranking paths for the ML stock-selection example.

Kept apart from the strategy lifecycle so the small-universe and replay panel
paths stay small and independently readable.  Both paths publish the data cutoff
they actually used and mark missing data as retryable.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any, cast

import polars as pl

from quantide.data.models.daily_bars import daily_bars
from quantide.factors.alpha import standardize_features
from quantide.factors.registry import all_factor_ids, compute_feature_panel
from quantide.strategies.example._ml_observability import (
    build_full_ranking,
    clear_last_provenance,
    take_last_provenance,
)
from quantide.strategies.example._ml_support import (
    InsufficientTrainingDataError,
    _attach_historical_eligibility,
    _fit_ml_model,
    _ranked_prediction_result,
    _retrain_replay_model,
)

if TYPE_CHECKING:
    from quantide.core.ports.broker import StrategyBroker


class MLRank:
    """Compute ranked candidates for the live small path and the panel path."""

    if TYPE_CHECKING:
        broker: StrategyBroker
        top_k: int
        bar_interval: str
        train_window: int
        future_return_horizon: int
        use_lightgbm: bool
        label_kind: str
        seed: int
        custom_assets: list[str] | None
        selected_features: list[str]
        live_min_quote_coverage: float
        _model: object | None
        _model_engine: str
        _model_provenance: dict[str, Any]
        _last_full_ranking: list[dict[str, Any]]
        _model_pending: bool
        _model_due_logged: datetime.date | None
        _data_missing: bool
        _decision_waiting_on: str
        _rank_data_cutoff: datetime.date | None
        _last_data_missing_log: datetime.date | None
        _cached_norm_panel: pl.DataFrame | None
        _live_universe_assets: set[str] | None
        _universe_assets: list[str] | None

        def log(self, msg: str, *args: Any, level: str = "INFO", **kwargs: Any) -> None: ...
        def _is_live_mode(self) -> bool: ...
        def _load_model_from_store(self, day: datetime.date | None = None) -> bool: ...
        def _model_due(self, day: datetime.date) -> bool: ...
        def _save_model_artifact(
            self,
            model: object | None,
            engine: str,
            train_df: pl.DataFrame,
            *,
            effective_from: datetime.date,
        ) -> None: ...
        def _should_retrain(self, day_key: datetime.date) -> bool: ...
        def _resolve_signal_date(self, tm: datetime.datetime) -> datetime.date: ...
        def _ensure_backtest_panel(self, signal_date: datetime.date) -> None: ...
        def _pull_factor_frames(self, tm: datetime.datetime) -> list[pl.DataFrame]: ...

    def _mark_missing(self, is_live: bool, reason: str) -> None:
        """Mark this call retryable only when the caller runs live."""
        if is_live:
            self._data_missing = True
            self._decision_waiting_on = reason

    def _missing_rank_data(self, day: datetime.date, message: str, severity: str) -> bool:
        self._data_missing = True
        self._decision_waiting_on = message
        if self._last_data_missing_log != day:
            self._last_data_missing_log = day
            self.log(message, level=severity)
        return False

    def _live_panel_ready(
        self, hist_slice: pl.DataFrame, target_date: datetime.date, today: datetime.date
    ) -> bool:
        """Require today's bars for holdings and the configured universe coverage."""
        if target_date != today:
            return self._missing_rank_data(
                today, f"实盘行情缺失：今日({today}) 无行情，最新 {target_date}，不交易", "WARNING"
            )
        rows = hist_slice.filter(pl.col("date") == today)
        held = {
            asset
            for asset, position in self.broker.positions.items()
            if float(getattr(position, "shares", 0) or 0) > 0
        }
        present = set(rows["asset"].to_list())
        missing = sorted(asset for asset in held if asset not in present)
        if missing:
            return self._missing_rank_data(
                today, f"实盘行情缺失：持仓 {missing} 今日无行情，不交易", "ERROR"
            )
        coverage = len(present) / max(1, len(self._live_universe_assets or []))
        if coverage < self.live_min_quote_coverage:
            return self._missing_rank_data(
                today,
                f"实盘行情覆盖不足：{coverage:.1%} < {self.live_min_quote_coverage:.0%}，不交易",
                "ERROR",
            )
        return True

    def _refresh_live_rank_model(self, signal_date: datetime.date) -> bool:
        """Refresh the persisted model without retraining in a live decision callback."""
        # 后台任务可能已写入新模型；决策前重新解析一次最新 artifact。
        self._load_model_from_store(signal_date)
        if self._model is None:
            self._model_pending = True
            if self._model_due_logged != signal_date:
                self._model_due_logged = signal_date
                self.log(
                    "模型未就绪，等待后台重训；本次不交易",
                    level="WARNING",
                )
            return False
        if self._model_due(signal_date) and self._model_due_logged != signal_date:
            self._model_due_logged = signal_date
            self.log(
                "模型已到重训周期，继续使用当前模型直至后台更新",
                level="WARNING",
            )
        return True

    def _small_universe_panel(
        self, tm: datetime.datetime, is_live: bool
    ) -> tuple[pl.DataFrame, datetime.date, list[str]] | None:
        """Build the panel for the on-demand small universe, or mark it missing."""
        frames = self._pull_factor_frames(tm)
        if not frames:
            self._mark_missing(is_live, "实盘行情缺失：无法取得因子数据")
            return None
        panel = pl.concat(frames, how="diagonal_relaxed").with_columns(pl.col("date").cast(pl.Date))
        if panel.height < 5:
            self._mark_missing(is_live, "实盘行情不足：历史数据少于 5 条")
            return None
        feature_cols = self.selected_features or all_factor_ids(self.bar_interval)
        feat_df = compute_feature_panel(panel, feature_cols, interval=self.bar_interval)
        norm_df = _attach_historical_eligibility(self, standardize_features(feat_df, feature_cols))
        target_date: datetime.date = norm_df["date"].max()  # type: ignore[assignment]
        self._rank_data_cutoff = target_date
        return norm_df, target_date, feature_cols

    def _ensure_live_rank_model(self, target_date: datetime.date) -> bool:
        """Load the live model, marking "waiting for retrain" when it is absent."""
        if self._model is not None:
            return True
        self._load_model_from_store(target_date)
        if self._model is not None:
            return True
        self._model_pending = True
        self._mark_missing(True, "模型尚未就绪，等待后台重训")
        if self._model_due_logged != target_date:
            self._model_due_logged = target_date
            self.log("模型未就绪，等待后台重训；本次不交易", level="WARNING")
        return False

    def _train_rank_model(
        self,
        norm_df: pl.DataFrame,
        target_date: datetime.date,
        feature_cols: list[str],
    ) -> None:
        train_df = norm_df.filter(pl.col("date") < target_date)
        clear_last_provenance()
        try:
            self._model, self._model_engine = _fit_ml_model(
                train_df,
                train_window=self.train_window,
                horizon=self.future_return_horizon,
                use_lightgbm=self.use_lightgbm,
                feature_cols=feature_cols,
                label_kind=self.label_kind,
                seed=self.seed,
            )
        except InsufficientTrainingDataError as exc:
            self._model_pending = self._model is None
            self.log(f"模型训练数据不足: {exc}", level="WARNING")
            return
        self._model_provenance = take_last_provenance()
        self._save_model_artifact(
            self._model,
            self._model_engine,
            train_df,
            effective_from=target_date,
        )

    def _rank_model_ready(
        self,
        norm_df: pl.DataFrame,
        target_date: datetime.date,
        feature_cols: list[str],
        is_live: bool,
    ) -> bool:
        if is_live:
            return self._ensure_live_rank_model(target_date)
        if self._should_retrain(target_date):
            self._train_rank_model(norm_df, target_date, feature_cols)
        if self._model is None:
            self._mark_missing(True, "模型尚未就绪")
            return False
        return True

    def _rank_small_universe(
        self, tm: datetime.datetime, is_live: bool
    ) -> tuple[list[dict[str, Any]], dict[str, float], dict[str, int]]:
        """Pull and rank a small explicitly configured stock universe.

        轻量路径：不走 2000 只成分股的面板，直接按需拉取少量标的的日线，
        现场算因子并打分。适用两种情形：
          1) 全局行情数据层未就绪（单测 / 独立脚本 / 数据未连接），
             此时只能通过 get_bars 取数；
          2) 配置显式指定了 <=10 只标的（symbols / universe / symbol），
             拉少量标的比构建整面板更省。
        注意：本路径与回测路径必须保持同样的重训节奏（按交易日），
        否则实盘行为与回测不一致。
        """
        prepared = self._small_universe_panel(tm, is_live)
        if prepared is None:
            return [], {}, {}
        norm_df, target_date, feature_cols = prepared
        if not self._rank_model_ready(norm_df, target_date, feature_cols, is_live):
            return [], {}, {}
        cross_df = norm_df.filter(pl.col("date") == target_date)
        self._last_full_ranking = build_full_ranking(
            cross_df, self._model, self._model_engine, feature_cols
        )
        return _ranked_prediction_result(
            cross_df, self._model, self._model_engine, feature_cols, target_date, self.top_k
        )

    def _use_pull_bars(self) -> bool:
        """Whether the on-demand small path is the cheaper source."""
        return not getattr(daily_bars, "_initialized", False) or (
            self.custom_assets is not None and len(self.custom_assets) <= 10
        )

    def _replay_panel(
        self, tm: datetime.datetime, is_live: bool
    ) -> tuple[pl.DataFrame, datetime.date, datetime.date] | None:
        """Return the replay slice and the data cutoff, or mark it missing."""
        signal_date = self._resolve_signal_date(tm)
        self._ensure_backtest_panel(signal_date)
        panel = self._cached_norm_panel
        if panel is None or panel.is_empty():
            self._mark_missing(is_live, "实盘行情缺失：因子面板为空")
            return None
        hist_slice = panel.filter(pl.col("date") <= signal_date)
        if hist_slice.is_empty():
            self._mark_missing(is_live, "实盘行情缺失：信号日之前无可用行情")
            return None
        target_date = cast(datetime.date, hist_slice["date"].max())
        self._rank_data_cutoff = target_date
        return hist_slice, target_date, signal_date

    def _replay_rank_ready(
        self,
        hist_slice: pl.DataFrame,
        target_date: datetime.date,
        signal_date: datetime.date,
        is_live: bool,
    ) -> bool:
        """Require a usable model/panel before ranking a replay cross-section."""
        if is_live:
            if not self._live_panel_ready(hist_slice, target_date, signal_date):
                return False
            if not self._refresh_live_rank_model(signal_date):
                self._data_missing = True
                return False
        _retrain_replay_model(hist_slice, is_live, cast(Any, self), signal_date)
        if self._model is None:
            self._data_missing = True
            return False
        return True

    def _ranked_cross_section(
        self, hist_slice: pl.DataFrame, target_date: datetime.date
    ) -> pl.DataFrame:
        cross_filter = (
            (pl.col("date") == target_date)
            & (~pl.col("is_st"))
            & (pl.col("volume") > 0)
            & (pl.col("close") > 0)
        )
        if "_eligible" in hist_slice.columns:
            cross_filter = cross_filter & pl.col("_eligible").fill_null(False)
        return hist_slice.filter(cross_filter)

    def _rank_for_bar(
        self, tm: datetime.datetime
    ) -> tuple[list[dict[str, Any]], dict[str, float], dict[str, int]]:
        """Compute ranked stock candidates, latest close map, and full rank map."""
        is_live = self._is_live_mode()
        if self._use_pull_bars():
            return self._rank_small_universe(tm, is_live)
        prepared = self._replay_panel(tm, is_live)
        if prepared is None:
            return [], {}, {}
        hist_slice, target_date, signal_date = prepared
        if not self._replay_rank_ready(hist_slice, target_date, signal_date, is_live):
            return [], {}, {}
        cross_df = self._ranked_cross_section(hist_slice, target_date)
        if cross_df.is_empty():
            return [], {}, {}
        cols = self.selected_features or all_factor_ids(self.bar_interval)
        self._last_full_ranking = build_full_ranking(
            cross_df, self._model, self._model_engine, cols
        )
        return _ranked_prediction_result(
            cross_df,
            self._model,
            self._model_engine,
            cols,
            target_date,
            self.top_k,
        )
