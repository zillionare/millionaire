"""Backtest presets and baseline-vs-variant ablation reports for research CLI/Web."""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, cast

import polars as pl
from loguru import logger

from quantide.core.enums import FrameType
from quantide.data.models.calendar import calendar
from quantide.data.sqlite import db
from quantide.factors.universe import UniverseFilterConfig
from quantide.service.attribution import explain_prediction
from quantide.service.factor_audit import (
    feature_audit_binding,
    record_backtest_audit_binding,
)
from quantide.service.factor_presets import (
    FactorPreset,
    class_interval,
    resolve_preset_selection,
    resolve_strategy,
    strategy_interval,
    validate_preset,
)
from quantide.service.metrics import metrics
from quantide.service.runner import BacktestRunner
from quantide.service.shadow_support import config_symbols


def _parse_pct(value: Any) -> float | None:
    if value in (None, "", "N/A"):
        return None
    try:
        return float(str(value).strip().rstrip("%")) / 100.0
    except ValueError:
        return None


def _parse_number(value: Any) -> float | None:
    if value in (None, "", "N/A"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _metrics_payload(
    portfolio_id: str,
    start: dt.date,
    end: dt.date,
    *,
    benchmark: str = "",
) -> dict[str, Any]:
    from quantide.service.benchmarks import benchmark_returns_frame

    baseline, _ = benchmark_returns_frame(benchmark, start, end) if benchmark else (None, "")
    stats = metrics(
        portfolio_id, baseline_returns=baseline, start=start, end=end, allow_partial=True
    )
    values: dict[str, Any] = {}
    if stats is not None and "Value" in stats.columns:
        values = cast(dict[str, Any], stats["Value"].to_dict())
    return {
        "portfolio_id": portfolio_id,
        "annual_return": _parse_pct(values.get("CAGR")),
        "total_returns": _parse_pct(values.get("Total Return")),
        "max_drawdown": _parse_pct(values.get("Max Drawdown")),
        "sharpe": _parse_number(values.get("Sharpe Ratio")),
        "sortino": _parse_number(values.get("Sortino Ratio")),
        "calmar": _parse_number(values.get("Calmar Ratio")),
        "alpha": _parse_pct(values.get("Alpha (ann.)")),
        "beta": _parse_number(values.get("Beta")),
        "information_ratio": _parse_number(values.get("Information Ratio")),
        "raw": values,
    }


def _trade_cost_summary(portfolio_id: str) -> dict[str, float]:
    trades = db.trades_all(portfolio_id)
    if trades is None or trades.is_empty():
        return {"turnover": 0.0, "total_fees": 0.0, "trade_count": 0.0}
    amount = (
        pl.col("amount").cast(pl.Float64).abs().sum() if "amount" in trades.columns else pl.lit(0.0)
    )
    fees = pl.col("fee").cast(pl.Float64).sum() if "fee" in trades.columns else pl.lit(0.0)
    row = trades.select(amount.alias("amount"), fees.alias("fee")).row(0, named=True)
    assets = db.query_assets(portfolio_id)
    avg_equity = 1.0
    if assets is not None and not assets.is_empty() and "total" in assets.columns:
        mean = assets["total"].cast(pl.Float64).mean()
        avg_equity = float(cast(Any, mean)) if mean else 1.0
    return {
        "turnover": float(row["amount"] or 0.0) / max(abs(avg_equity), 1.0),
        "total_fees": float(row["fee"] or 0.0),
        "trade_count": float(trades.height),
    }


def _equity_curve(portfolio_id: str) -> list[dict[str, Any]]:
    assets = db.query_assets(portfolio_id)
    if assets is None or assets.is_empty():
        return []
    assets = assets.sort("dt")
    return [
        {"date": str(row.get("dt")), "total": _parse_number(row.get("total"))}
        for row in assets.iter_rows(named=True)
    ]


def _annualized_turnover(turnover: float, start: dt.date, end: dt.date) -> float:
    years = max((end - start).days / 365.25, 1 / 252)
    return turnover / years


_EXECUTION_CONTRACT_KEYS = {
    "fill_mode",
    "slippage",
    "fill_timing",
    "slippage_pct",
    "commission",
    "stamp_duty",
    "transfer_fee",
    "min_commission",
    "seed",
}

_FIXED_CONTRACT_KEYS: tuple[str, ...] = (
    "universe_mode",
    "universe_size",
    "universe_seed",
    "index_pool_codes",
    "market_cap_trim_pct",
    "universe_rebalance_days",
    "min_listing_days",
    "exclude_st",
    "exclude_suspended",
    "exclude_limit_locked_on_close",
    "max_universe_size",
    "fill_mode",
    "slippage",
    "fill_timing",
    "slippage_pct",
    "commission",
    "stamp_duty",
    "transfer_fee",
    "min_commission",
    "seed",
)


def _canonical_filter(config: dict[str, Any]) -> dict[str, Any]:
    nested = config.get("universe_filter")
    merged = {**config, **(nested if isinstance(nested, dict) else {})}
    filter_values = UniverseFilterConfig.from_mapping(merged, max_universe_size=None)
    # ``index_pit``/``random_sample`` promise the whole index union or a seeded
    # sample of the tradable cross-section; a legacy ``max_universe_size`` cap
    # must not pre-truncate them by market cap or traded amount.
    from quantide.strategies.example._ml_support import UNCAPPED_UNIVERSE_MODES

    mode = str(merged.get("universe_mode") or "").strip()
    if mode in UNCAPPED_UNIVERSE_MODES and filter_values.max_universe_size is not None:
        filter_values = replace(filter_values, max_universe_size=None)
    return filter_values.as_dict()


def _number(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fill_mode(config: dict[str, Any], strategy_cls: Any = None) -> str:
    from quantide.service.backtest_options import resolve_fill_mode

    return resolve_fill_mode(config, strategy_cls)


def _fill_variant(config: dict[str, Any], strategy_cls: Any = None) -> str:
    """Record the resolved variant; ``auction_close``/``close`` share one (D-47)."""
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls).variant


def _decision_lead_minutes(config: dict[str, Any], strategy_cls: Any = None) -> int:
    """Record ``n`` so changing it turns an old ablation contract stale (D-47)."""
    from quantide.service.backtest_options import resolve_execution

    return resolve_execution(config, strategy_cls).lead_minutes


def _slippage(config: dict[str, Any]) -> float:
    """Use the same slippage resolver as the execution path."""
    from quantide.service.backtest_options import resolve_slippage

    return resolve_slippage(config)


def _effective_contract(config: dict[str, Any], strategy_cls: Any = None) -> dict[str, Any]:
    """Resolve the same effective selection/execution values the strategy consumes."""
    from quantide.service.backtest_params import normalize_fee_keys

    config = normalize_fee_keys(config)
    filter_values = _canonical_filter(config)
    top_k = max(1, _integer(config.get("top_k"), 5))
    values: dict[str, Any] = {
        key: filter_values[key]
        for key in _FIXED_CONTRACT_KEYS
        if key in filter_values and key not in _EXECUTION_CONTRACT_KEYS
    }
    values.update(
        {
            "universe_mode": str(config.get("universe_mode", "market_cap_trim")).strip(),
            "universe_size": max(top_k, _integer(config.get("universe_size"), 2000)),
            "universe_seed": _integer(config.get("universe_seed"), 42),
            "index_pool_codes": [str(item) for item in config.get("index_pool_codes") or []],
            "market_cap_trim_pct": min(
                0.5, max(0.0, _number(config.get("market_cap_trim_pct"), 0.05))
            ),
            "universe_rebalance_days": max(1, _integer(config.get("universe_rebalance_days"), 20)),
            "fill_mode": _fill_mode(config, strategy_cls),
            "fill_variant": _fill_variant(config, strategy_cls),
            "decision_lead_minutes": _decision_lead_minutes(config, strategy_cls),
            "slippage": _slippage(config),
            "commission": _number(config.get("commission"), 0.0),
            "stamp_duty": _number(config.get("stamp_duty", config.get("stamp_tax")), 0.0),
            "transfer_fee": _number(config.get("transfer_fee"), 0.0),
            "min_commission": _number(config.get("min_commission"), 0.0),
            "seed": _integer(config.get("seed"), 0),
            "symbols": config_symbols(config, include_universe=True) or None,
        }
    )
    return values


def _contract_conflicts(baseline: dict[str, Any], variant: dict[str, Any]) -> list[str]:
    return [
        key for key in sorted(set(baseline) | set(variant)) if baseline.get(key) != variant.get(key)
    ]


def backtest_config_for_class(
    strategy_id: str,
    cls: Any,
    preset: FactorPreset | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    """Effective backtest config: strategy defaults, then preset, then explicit params."""
    default_fn = getattr(cls, "default_config", None)
    config = dict(default_fn() if callable(default_fn) else getattr(cls, "PARAMS", {}) or {})
    if preset is not None:
        if preset.strategy_id != strategy_id:
            raise ValueError(
                f"组合 {preset.preset_id} 绑定策略 {preset.strategy_id}，不能用于 {strategy_id}"
            )
        config.update(preset.to_config())
    if params:
        config.update(params)
    interval = class_interval(cls)
    supplied = str(config.get("bar_interval") or interval).strip()
    if supplied != interval:
        raise ValueError(f"配置周期 {supplied} 与策略周期 {interval} 不匹配")
    config["bar_interval"] = interval
    return config


def _config_for(
    strategy_id: str,
    preset: FactorPreset | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    return backtest_config_for_class(strategy_id, resolve_strategy(strategy_id), preset, params)


def _signal_date(tm: Any) -> dt.date | None:
    if isinstance(tm, dt.datetime):
        if tm.time() > dt.time(9, 30):
            return tm.date()
        decision = tm.date()
    elif isinstance(tm, dt.date):
        decision = tm
    else:
        return None
    try:
        return calendar.day_shift(decision, -1)
    except Exception:
        return decision - dt.timedelta(days=1)


def _explain_with_class(
    strategy_cls: Any,
    config: dict[str, Any],
    run_id: str,
    asset: str,
    signal_date: dt.date,
    start: dt.date,
    end: dt.date,
) -> dict[str, Any] | None:
    from quantide.service import attribution

    if not attribution.supports_attribution(strategy_cls):
        return None
    try:
        strategy = strategy_cls(
            attribution._AttributionBroker(
                attribution.load_holdings_at(run_id, signal_date), end, start
            ),
            config,
        )
        strategy._positions_by_date = attribution.load_positions_by_date(run_id)
        explainer = getattr(strategy, "explain_prediction", None)
        if not callable(explainer):
            return None
        return cast(dict[str, Any] | None, explainer(asset, signal_date, start, end))
    except Exception:
        logger.exception(f"策略内 SHAP 回退失败: portfolio={run_id} asset={asset}")
        return None


def _shap_predictions(
    run_id: str,
    start: dt.date,
    end: dt.date,
    strategy_cls: Any = None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    trades = db.trades_all(run_id)
    if trades is None or trades.is_empty() or "tm" not in trades.columns:
        return []
    seen: set[tuple[str, dt.date]] = set()
    predictions: list[dict[str, Any]] = []
    for row in trades.iter_rows(named=True):
        asset = str(row.get("asset") or "")
        signal_date = _signal_date(row.get("tm"))
        if not asset or signal_date is None or (asset, signal_date) in seen:
            continue
        seen.add((asset, signal_date))
        try:
            explanation = explain_prediction(run_id, asset, signal_date, bt_start=start, bt_end=end)
        except Exception:
            logger.exception(
                f"消融 SHAP 计算失败: portfolio={run_id} asset={asset} signal={signal_date}"
            )
            continue
        if explanation is None and strategy_cls is not None and config is not None:
            explanation = _explain_with_class(
                strategy_cls, config, run_id, asset, signal_date, start, end
            )
        if explanation:
            predictions.append(explanation)
    return predictions


def _shap_top_features(
    run_id: str,
    start: dt.date,
    end: dt.date,
    strategy_cls: Any = None,
    config: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    predictions = _shap_predictions(run_id, start, end, strategy_cls, config)
    if not predictions:
        return [], ["shap_unavailable"]
    totals: dict[str, float] = {}
    for explanation in predictions:
        for item in explanation.get("features") or []:
            name = str(item.get("name") or "")
            if not name:
                continue
            totals[name] = totals.get(name, 0.0) + abs(float(item.get("total") or 0.0))
    overall = sum(totals.values())
    if overall <= 0:
        return [], ["shap_unavailable"]
    count = len(predictions)
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return (
        [
            {
                "feature": name,
                "name": name,
                "mean_abs_shap": round(total / count, 6),
                "share": round(total / overall, 6),
            }
            for name, total in ranked
        ],
        [],
    )


def _execute_backtest(
    strategy_cls: Any,
    config: dict[str, Any],
    start: dt.date,
    end: dt.date,
    initial_cash: float,
    run_id: str,
    interval: str,
    *,
    benchmark: str = "",
) -> dict[str, Any]:
    runner = BacktestRunner()
    return asyncio.run(
        runner.run(
            strategy_cls=strategy_cls,
            config=config,
            start_date=start,
            end_date=end,
            frame_type=FrameType(interval),
            initial_cash=initial_cash,
            portfolio_id=run_id,
            save_logs=False,
            benchmark=benchmark,
        )
    )


def _backtest_payload(
    *,
    strategy_id: str,
    preset: FactorPreset | None,
    start: dt.date,
    end: dt.date,
    initial_cash: float,
    run_id: str,
    config: dict[str, Any],
    cls: type,
    benchmark: str = "",
) -> dict[str, Any]:
    metrics_payload = _metrics_payload(run_id, start, end, benchmark=benchmark)
    costs = _trade_cost_summary(run_id)
    shap_features, shap_diagnostics = _shap_top_features(run_id, start, end, cls, config)
    return {
        "portfolio_id": run_id,
        "strategy_id": strategy_id,
        "preset_id": preset.preset_id if preset is not None else None,
        "benchmark": benchmark or None,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "initial_cash": initial_cash,
        "config": config,
        "features": list(config.get("features") or []),
        "metrics": metrics_payload,
        "turnover": _annualized_turnover(costs["turnover"], start, end),
        "total_fees": costs["total_fees"],
        "trade_count": int(costs["trade_count"]),
        "equity_curve": _equity_curve(run_id),
        "shap_top_features": shap_features,
        "diagnostics": shap_diagnostics,
    }


def _freeze_experiment_binding(
    config: dict[str, Any],
    interval: str,
    start: dt.date,
    end: dt.date,
    run_id: str,
    *,
    strategy_name: str = "",
) -> None:
    binding = feature_audit_binding(
        config,
        interval,
        strategy_name=strategy_name,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        run_id=run_id,
    )
    record_backtest_audit_binding(run_id, config, interval, run_id=run_id, binding=binding)


def _record_experiment_result(
    config: dict[str, Any],
    interval: str,
    start: dt.date,
    end: dt.date,
    run_id: str,
    execution: dict[str, Any],
) -> dict[str, Any]:
    diagnostics = (execution or {}).get("universe_diagnostics") or {}
    record_backtest_audit_binding(
        run_id,
        config,
        interval,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        run_id=run_id,
        model_ref=str(execution.get("model_ref") or ""),
        diagnostics=diagnostics,
    )
    return diagnostics


def _prepare_single_config(
    strategy_id: str,
    preset: FactorPreset | None,
    params: dict[str, Any] | None,
    fixed: dict[str, Any] | None,
    benchmark: str | None,
    start: dt.date,
    end: dt.date,
) -> tuple[dict[str, Any], str]:
    from quantide.service.benchmarks import validate_benchmark_selection

    config = _config_for(strategy_id, preset, params)
    if fixed:
        config.update(fixed)
    raw = benchmark if benchmark is not None else config.get("benchmark", "")
    config.pop("benchmark", None)
    return config, validate_benchmark_selection(str(raw or ""), start, end)


def run_single_backtest(
    strategy_id: str,
    *,
    start: dt.date,
    end: dt.date,
    preset: FactorPreset | None = None,
    params: dict[str, Any] | None = None,
    initial_cash: float = 1_000_000.0,
    portfolio_id: str | None = None,
    fixed: dict[str, Any] | None = None,
    benchmark: str | None = None,
) -> dict[str, Any]:
    """Execute one isolated backtest and return metrics, fees and equity curve."""
    from quantide.service.backtest_options import resolve_execution
    from quantide.service.research_cli import _ensure_data

    _ensure_data()
    config, benchmark = _prepare_single_config(
        strategy_id, preset, params, fixed, benchmark, start, end
    )
    resolve_execution(config, resolve_strategy(strategy_id))
    portfolio_id = portfolio_id or uuid.uuid4().hex
    interval = strategy_interval(strategy_id)
    _freeze_experiment_binding(
        config, interval, start, end, portfolio_id, strategy_name=strategy_id
    )
    execution = _execute_backtest(
        resolve_strategy(strategy_id),
        config,
        start,
        end,
        initial_cash,
        portfolio_id,
        interval,
        benchmark=benchmark,
    )
    payload = _backtest_payload(
        strategy_id=strategy_id,
        preset=preset,
        start=start,
        end=end,
        initial_cash=initial_cash,
        run_id=portfolio_id,
        config=config,
        cls=resolve_strategy(strategy_id),
        benchmark=benchmark,
    )
    payload["universe_diagnostics"] = _record_experiment_result(
        config, interval, start, end, portfolio_id, execution
    )
    payload["model_ref"] = str(execution.get("model_ref") or "")
    return payload


@dataclass(frozen=True)
class AblationStudySpec:
    """Baseline and 1-5 variants sharing every execution condition."""

    baseline_preset_id: str
    variant_preset_ids: tuple[str, ...]
    start: dt.date
    end: dt.date
    principal: float = 1_000_000.0
    commission: float = 1e-4
    stamp_tax: float = 5e-4
    transfer_fee: float = 1e-5
    min_commission: float = 5.0
    seed: int = 42
    strategy_id: str = ""
    universe_filter: dict[str, Any] = field(default_factory=dict)
    #: AC-6004 strict contract: non-empty turns on the comparable ablation below.
    removed_source_interval: str = ""
    #: Local store the signed snapshot is read from; empty uses the configured home.
    data_home: str = ""
    #: Optional caller-pinned snapshot digest; a different signed content is rejected.
    expected_snapshot: str = ""
    #: Shared parameter overrides applied to both runs (still part of the contract).
    params: dict[str, Any] = field(default_factory=dict)

    def fixed_config(self) -> dict[str, Any]:
        return {
            "commission": self.commission,
            "stamp_duty": self.stamp_tax,
            "transfer_fee": self.transfer_fee,
            "min_commission": self.min_commission,
            "seed": self.seed,
            "universe_filter": dict(self.universe_filter),
        }

    def __post_init__(self) -> None:
        if self.removed_source_interval:
            if len(self.variant_preset_ids) > 1:
                raise ValueError("严格源周期消融一次只接受一个 Variant（可省略以内存派生）")
            if any(str(key) == "features" for key in self.params):
                raise ValueError("严格来源周期消融的共享参数不能覆盖 features")
        elif not 1 <= len(self.variant_preset_ids) <= 5:
            raise ValueError("请选择 1 至 5 个对比组合。")
        if len(set(self.variant_preset_ids)) != len(self.variant_preset_ids):
            raise ValueError("对比组合不能重复。")
        if self.baseline_preset_id in self.variant_preset_ids:
            raise ValueError("基准组合不能同时作为对比组合。")
        if self.start > self.end:
            raise ValueError("开始日期不能晚于结束日期")


def _variant_shap(baseline: dict[str, Any], variant: dict[str, Any]) -> list[dict[str, Any]]:
    changed = set(variant.get("features") or []) ^ set(baseline.get("features") or [])
    features = variant.get("shap_top_features") or []
    if not changed:
        return features
    return [item for item in features if item.get("feature") in changed]


def _shared_fixed(
    spec: AblationStudySpec, baseline_config: dict[str, Any], strategy_cls: Any
) -> dict[str, Any]:
    """Return the execution/fee values every run in one ablation must share."""
    baseline_contract = _effective_contract(baseline_config, strategy_cls)
    fixed = {**baseline_contract}
    fixed.update(spec.fixed_config())
    if not spec.universe_filter:
        fixed["universe_filter"] = _canonical_filter(baseline_config)
    if baseline_contract.get("symbols"):
        fixed["symbols"] = list(baseline_contract["symbols"])
    return fixed


def _comparison(baseline: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
    b_metrics = baseline["metrics"]
    v_metrics = variant["metrics"]
    annual = _parse_number(v_metrics.get("annual_return"))
    baseline_annual = _parse_number(b_metrics.get("annual_return"))
    return {
        "preset_id": variant.get("preset_id"),
        "portfolio_id": variant["portfolio_id"],
        "annual_return": annual,
        "annual_excess": (
            annual - baseline_annual if annual is not None and baseline_annual is not None else None
        ),
        "max_drawdown": v_metrics.get("max_drawdown"),
        "max_drawdown_delta": (
            (v_metrics.get("max_drawdown") or 0.0) - (b_metrics.get("max_drawdown") or 0.0)
        ),
        "sharpe": v_metrics.get("sharpe"),
        "calmar": v_metrics.get("calmar"),
        "turnover": variant["turnover"],
        "total_fees": variant["total_fees"],
        "equity_curve": variant["equity_curve"],
        "shap_top_features": _variant_shap(baseline, variant),
    }


def _spec_payload(spec: AblationStudySpec) -> dict[str, Any]:
    """Return the immutable comparison window shared by every ablation report."""
    return {
        "baseline_preset_id": spec.baseline_preset_id,
        "variant_preset_ids": list(spec.variant_preset_ids),
        "start": spec.start.isoformat(),
        "end": spec.end.isoformat(),
        "principal": spec.principal,
        "commission": spec.commission,
        "stamp_tax": spec.stamp_tax,
        "transfer_fee": spec.transfer_fee,
        "min_commission": spec.min_commission,
        "seed": spec.seed,
        "universe_filter": spec.universe_filter,
    }


def run_ablation(spec: AblationStudySpec) -> dict[str, Any]:
    """Run baseline and variants sequentially under identical fixed conditions."""
    if spec.removed_source_interval:
        from quantide.service.ablation_strict import run_strict_ablation

        return run_strict_ablation(spec)

    from quantide.service.research_cli import _ensure_data

    baseline_preset = validate_preset(resolve_preset_selection(spec.baseline_preset_id))
    variants = [validate_preset(resolve_preset_selection(key)) for key in spec.variant_preset_ids]
    strategy_id = spec.strategy_id or baseline_preset.strategy_id
    for preset in (baseline_preset, *variants):
        if preset.strategy_id != strategy_id:
            raise ValueError("基准组合和对比组合必须使用同一策略。")
    strategy_cls = resolve_strategy(strategy_id)
    baseline_config = _config_for(strategy_id, baseline_preset, None)
    baseline_contract = _effective_contract(baseline_config, strategy_cls)
    for preset in variants:
        variant_config = _config_for(strategy_id, preset, None)
        conflicts = _contract_conflicts(
            baseline_contract, _effective_contract(variant_config, strategy_cls)
        )
        if conflicts:
            raise ValueError(
                "请保持组合的选股范围和交易条件相同，当前差异：" + ", ".join(conflicts)
            )
    _ensure_data()
    fixed = _shared_fixed(spec, baseline_config, strategy_cls)
    baseline = run_single_backtest(
        strategy_id,
        start=spec.start,
        end=spec.end,
        preset=baseline_preset,
        initial_cash=spec.principal,
        fixed=fixed,
    )
    runs = [
        run_single_backtest(
            strategy_id,
            start=spec.start,
            end=spec.end,
            preset=preset,
            initial_cash=spec.principal,
            fixed=fixed,
        )
        for preset in variants
    ]
    return {
        "spec": _spec_payload(spec),
        "strategy_id": strategy_id,
        "preset_names": {
            key: preset.name
            for key, preset in zip(
                (spec.baseline_preset_id, *spec.variant_preset_ids),
                (baseline_preset, *variants),
                strict=True,
            )
        },
        "baseline": baseline,
        "variants": [_comparison(baseline, run) for run in runs],
    }


__all__ = [
    "AblationStudySpec",
    "run_ablation",
    "run_single_backtest",
]
