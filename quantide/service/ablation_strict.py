"""AC-6004 strict source-interval ablation runner (opt-in at ``run_ablation``).

``research_backtest.run_ablation`` delegates here only when a source interval is
declared.  The legacy preset-vs-preset ablation keeps its own path.  Everything
below reuses the existing backtest/report helpers; it only adds the strict
contract, the single-snapshot replay and the comparable report fields.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.audit.models import canonical_hash
from quantide.service import research_backtest as backtest
from quantide.service.ablation_contract import (
    MARKET_LOCK,
    SUPPORTED_STRATEGY_INTERVAL,
    AblationContractError,
    FeatureSplit,
    attribution_payload,
    contract_conflicts,
    experiment_identity,
    materialize_signed_market,
    metric_deltas,
    resolve_variant,
    sanitize_slot_capture,
    snapshot_payload,
    split_source_interval,
    strict_contract,
    verify_materialized_market,
)
from quantide.service.factor_presets import (
    FactorPreset,
    load_preset,
    resolve_strategy,
    strategy_interval,
)
from quantide.service.strategy_market import (
    coverage_bypassed,
    offline_market,
    prepare_local_market,
)


@dataclass(frozen=True)
class _StrictRun:
    spec: Any
    strategy_id: str
    strategy_cls: Any
    baseline_preset: FactorPreset
    variant_preset: FactorPreset
    split: FeatureSplit
    snapshot: Any
    baseline: dict[str, Any]
    variant: dict[str, Any]
    baseline_config: dict[str, Any]
    #: Canonical effective contract captured before execution, so a run-time
    #: mutation can never change the experiment identity after the fact.
    contract_hash: str
    #: Bounded decision-time TreeSHAP captured from each run's actual model.
    baseline_attribution: dict[str, Any] | None = None
    variant_attribution: dict[str, Any] | None = None


def _strict_presets(spec: Any) -> tuple[FactorPreset, FactorPreset, FeatureSplit, str]:
    baseline_preset = load_preset(spec.baseline_preset_id)
    strategy_id = spec.strategy_id or baseline_preset.strategy_id
    if baseline_preset.strategy_id != strategy_id:
        raise AblationContractError(
            "not_equivalent_run", "strategy_id 与 Baseline 组合绑定的策略不一致"
        )
    interval = strategy_interval(strategy_id)
    if interval != SUPPORTED_STRATEGY_INTERVAL:
        raise AblationContractError(
            "unsupported_strategy",
            f"本切片只支持 {SUPPORTED_STRATEGY_INTERVAL} 策略；收到 {interval}",
        )
    split = split_source_interval(baseline_preset, spec.removed_source_interval)
    saved = load_preset(spec.variant_preset_ids[0]) if spec.variant_preset_ids else None
    return baseline_preset, resolve_variant(baseline_preset, saved, split), split, strategy_id


def _strict_configs(
    spec: Any,
    strategy_cls: Any,
    baseline_preset: FactorPreset,
    variant_preset: FactorPreset,
) -> tuple[dict[str, Any], dict[str, Any], str]:

    baseline_config = backtest.backtest_config_for_class(
        spec.strategy_id or baseline_preset.strategy_id,
        strategy_cls,
        baseline_preset,
        spec.params or None,
    )
    variant_config = backtest.backtest_config_for_class(
        spec.strategy_id or baseline_preset.strategy_id,
        strategy_cls,
        variant_preset,
        spec.params or None,
    )
    fixed = backtest._shared_fixed(spec, baseline_config, strategy_cls)
    baseline_config.update(fixed)
    variant_config.update(fixed)
    baseline_contract = strict_contract(baseline_config, strategy_cls)
    conflicts = contract_conflicts(
        baseline_contract,
        strict_contract(variant_config, strategy_cls),
    )
    if conflicts:
        raise AblationContractError(
            "not_equivalent_run",
            "Variant 只允许移除声明因子；有效合同不一致: " + ", ".join(conflicts),
        )
    if backtest._fill_variant(baseline_config, strategy_cls) != "next_open":
        raise AblationContractError("unsupported_execution", "本切片要求显式的 next_open 成交模式")
    return baseline_config, variant_config, canonical_hash(baseline_contract)


def _execute_with_capture(
    *,
    cls: Any,
    config: dict[str, Any],
    spec: Any,
    portfolio_id: str,
    interval: str,
    capture_attribution: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Execute one real backtest, optionally recording decision-time TreeSHAP."""
    from quantide.service.decision_attribution import collect_decision_attribution

    if not capture_attribution:
        execution = backtest._execute_backtest(
            cls, config, spec.start, spec.end, spec.principal, portfolio_id, interval
        )
        return execution, None
    with collect_decision_attribution() as sink:
        execution = backtest._execute_backtest(
            cls, config, spec.start, spec.end, spec.principal, portfolio_id, interval
        )
    return execution, sink.payload()


def _build_run_payload(
    *,
    strategy_id: str,
    preset: FactorPreset,
    config: dict[str, Any],
    spec: Any,
    portfolio_id: str,
    interval: str,
    execution: dict[str, Any],
    attribution: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the report payload from one finished real execution."""
    payload = backtest._backtest_payload(
        strategy_id=strategy_id,
        preset=preset,
        start=spec.start,
        end=spec.end,
        initial_cash=spec.principal,
        run_id=portfolio_id,
        config=config,
        cls=resolve_strategy(strategy_id),
    )
    payload["universe_diagnostics"] = backtest._record_experiment_result(
        config, interval, spec.start, spec.end, portfolio_id, execution
    )
    payload["model_ref"] = str(execution.get("model_ref") or "")
    if attribution is not None:
        payload["decision_attribution"] = attribution
    return payload


def _run_snapshot_backtest(
    *,
    strategy_id: str,
    preset: FactorPreset,
    config: dict[str, Any],
    spec: Any,
    portfolio_id: str,
    snapshot: Path,
    digest: str,
    capture_attribution: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run the real engine on the exact materialised snapshot bytes.

    When ``capture_attribution`` is set, a bounded decision-time sink records the
    actual model's TreeSHAP for each slot's selected targets and is returned
    alongside the backtest payload.
    """
    interval = strategy_interval(strategy_id)
    cls = resolve_strategy(strategy_id)
    scratch = Path(tempfile.mkdtemp(prefix="quantide-ablation-run-"))
    try:
        verify_materialized_market(snapshot, digest)
        market = prepare_local_market(snapshot, scratch, spec.start, spec.end, interval)
        with coverage_bypassed(), offline_market(*market, scratch):
            verify_materialized_market(snapshot, digest)
            backtest._freeze_experiment_binding(
                config, interval, spec.start, spec.end, portfolio_id, strategy_name=strategy_id
            )
            execution, attribution = _execute_with_capture(
                cls=cls,
                config=config,
                spec=spec,
                portfolio_id=portfolio_id,
                interval=interval,
                capture_attribution=capture_attribution,
            )
            payload = _build_run_payload(
                strategy_id=strategy_id,
                preset=preset,
                config=config,
                spec=spec,
                portfolio_id=portfolio_id,
                interval=interval,
                execution=execution,
                attribution=attribution,
            )
        verify_materialized_market(snapshot, digest)
        return payload, attribution
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _spec_payload(spec: Any, run: _StrictRun) -> dict[str, Any]:
    payload = backtest._spec_payload(spec)
    payload.update(
        {
            "removed_source_interval": spec.removed_source_interval,
            "expected_snapshot": spec.expected_snapshot,
            "strategy_id": run.strategy_id,
            "feature_diff_hash": run.split.diff_hash,
            "contract": {
                "status": "comparable",
                "removed_source_interval": spec.removed_source_interval,
                "kept_source_intervals": sorted(set(run.split.kept_intervals.values())),
                "removed_source_intervals": sorted(set(run.split.removed_intervals.values())),
                "effective_contract_hash": run.contract_hash,
            },
        }
    )
    return payload


def strict_identity_payload(
    spec: Any,
    *,
    strategy_id: str,
    baseline_preset: FactorPreset,
    variant_preset: FactorPreset,
    split: FeatureSplit,
    snapshot_digest: str,
    contract_hash: str,
) -> dict[str, Any]:
    """Deterministic facts that identify one strict comparison.

    Only content facts enter here: the canonical effective contract (pool,
    ``top_k``, training windows, label kind, fees, seed, execution), the signed
    snapshot digest, the declared factor diff and the preset hashes.  Random
    portfolio ids, scratch paths and wall-clock stamps are deliberately absent,
    so a rerun of identical content keeps its id while any change to the shared
    parameters or the effective pool changes it.
    """
    return {
        "strategy_id": strategy_id,
        "strategy_interval": SUPPORTED_STRATEGY_INTERVAL,
        "start": spec.start.isoformat(),
        "end": spec.end.isoformat(),
        "principal": spec.principal,
        "seed": spec.seed,
        "commission": spec.commission,
        "stamp_tax": spec.stamp_tax,
        "transfer_fee": spec.transfer_fee,
        "min_commission": spec.min_commission,
        "data_snapshot": snapshot_digest,
        "feature_diff_hash": split.diff_hash,
        "baseline_preset_hash": baseline_preset.compute_hash(),
        "variant_preset_hash": variant_preset.compute_hash(),
        "effective_contract_hash": contract_hash,
    }


def _baseline_by_interval(split: FeatureSplit) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for name, interval in (*split.kept_intervals.items(), *split.removed_intervals.items()):
        grouped.setdefault(interval, []).append(name)
    return {name: sorted(values) for name, values in sorted(grouped.items())}


def _variant_report(
    spec: Any, run: _StrictRun, attribution: dict[str, Any] | None
) -> dict[str, Any]:
    item = backtest._comparison(run.baseline, run.variant)
    item.update(
        {
            "features": list(run.variant.get("features") or []),
            "removed_source_interval": spec.removed_source_interval,
            "kept_features": list(run.split.kept),
            "removed_features": list(run.split.removed),
            "by_interval": run.split.by_interval,
            "feature_diff_hash": run.split.diff_hash,
            "metric_deltas": metric_deltas(run.baseline, run.variant),
            "model_ref": str(run.variant.get("model_ref") or ""),
            "preset_hash": run.variant_preset.compute_hash(),
            "data_snapshot": run.snapshot.digest,
            "decision_attribution": attribution,
        }
    )
    return item


def _baseline_report(run: _StrictRun, attribution: dict[str, Any] | None) -> dict[str, Any]:
    return {
        **run.baseline,
        "kept_features": [*run.split.kept, *run.split.removed],
        "removed_features": [],
        "by_interval": {
            name: {"kept": names, "removed": []}
            for name, names in _baseline_by_interval(run.split).items()
        },
        "feature_diff_hash": run.split.diff_hash,
        "model_ref": str(run.baseline.get("model_ref") or ""),
        "preset_hash": run.baseline_preset.compute_hash(),
        "data_snapshot": run.snapshot.digest,
        "decision_attribution": attribution,
    }


def _sanitized_captures(
    run: _StrictRun,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Strip contributions from either side whose records cannot be trusted.

    The same validation feeds the top-level attribution block, so a failed side
    is isolated in ``baseline``/``variants[*].decision_attribution`` as well.
    """
    baseline = sanitize_slot_capture(
        run.baseline_attribution,
        expected_factors=[*run.split.kept, *run.split.removed],
        expected_intervals={
            **run.split.kept_intervals,
            **run.split.removed_intervals,
        },
        removed_factors=[],
        label="baseline",
    )
    variant = sanitize_slot_capture(
        run.variant_attribution,
        expected_factors=list(run.split.kept),
        expected_intervals=dict(run.split.kept_intervals),
        removed_factors=list(run.split.removed),
        label="variant",
    )
    return baseline, variant


def _strict_report(spec: Any, run: _StrictRun) -> dict[str, Any]:
    baseline_ref = str(run.baseline.get("model_ref") or "")
    variant_ref = str(run.variant.get("model_ref") or "")
    baseline_capture, variant_capture = _sanitized_captures(run)
    identity_payload = strict_identity_payload(
        spec,
        strategy_id=run.strategy_id,
        baseline_preset=run.baseline_preset,
        variant_preset=run.variant_preset,
        split=run.split,
        snapshot_digest=run.snapshot.digest,
        contract_hash=run.contract_hash,
    )
    return {
        "mode": "source_interval_ablation",
        "spec": _spec_payload(spec, run),
        "strategy_id": run.strategy_id,
        "experiment_id": experiment_identity(identity_payload),
        # The exact deterministic facts behind ``experiment_id`` so a reader can
        # recompute it without guessing which fields were bound.
        "identity_payload": identity_payload,
        "feature_diff": {
            "removed_source_interval": spec.removed_source_interval,
            **run.split.payload(),
        },
        "data_snapshot": snapshot_payload(run.snapshot),
        "baseline": _baseline_report(run, baseline_capture),
        "variants": [_variant_report(spec, run, variant_capture)],
        "attribution": attribution_payload(
            run.strategy_cls,
            baseline_ref=baseline_ref,
            variant_ref=variant_ref,
            baseline_features=run.baseline.get("shap_top_features") or [],
            variant_features=run.variant.get("shap_top_features") or [],
            collected=bool(
                run.baseline.get("shap_top_features") or run.variant.get("shap_top_features")
            ),
            baseline_slots=baseline_capture,
            variant_slots=variant_capture,
            kept_features=run.split.kept,
            removed_features=run.split.removed,
            kept_intervals=run.split.kept_intervals,
            removed_intervals=run.split.removed_intervals,
        ),
    }


def _run_both(
    *,
    strategy_id: str,
    baseline_preset: FactorPreset,
    variant_preset: FactorPreset,
    baseline_config: dict[str, Any],
    variant_config: dict[str, Any],
    spec: Any,
    directory: Path,
    digest: str,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any], dict[str, Any] | None]:
    """Replay baseline then variant on the same snapshot with slot capture."""
    with MARKET_LOCK:
        baseline, baseline_attribution = _run_snapshot_backtest(
            strategy_id=strategy_id,
            preset=baseline_preset,
            config=baseline_config,
            spec=spec,
            portfolio_id=uuid.uuid4().hex,
            snapshot=directory,
            digest=digest,
            capture_attribution=True,
        )
        variant, variant_attribution = _run_snapshot_backtest(
            strategy_id=strategy_id,
            preset=variant_preset,
            config=variant_config,
            spec=spec,
            portfolio_id=uuid.uuid4().hex,
            snapshot=directory,
            digest=digest,
            capture_attribution=True,
        )
    return baseline, baseline_attribution, variant, variant_attribution


@dataclass(frozen=True)
class _StrictSetup:
    """Immutable contract facts resolved before any market replay starts."""

    strategy_id: str
    strategy_cls: Any
    baseline_preset: FactorPreset
    variant_preset: FactorPreset
    split: FeatureSplit
    baseline_config: dict[str, Any]
    variant_config: dict[str, Any]
    contract_hash: str


def _prepare_strict(spec: Any) -> _StrictSetup:
    baseline_preset, variant_preset, split, strategy_id = _strict_presets(spec)
    strategy_cls = resolve_strategy(strategy_id)
    baseline_config, variant_config, contract_hash = _strict_configs(
        spec, strategy_cls, baseline_preset, variant_preset
    )
    return _StrictSetup(
        strategy_id=strategy_id,
        strategy_cls=strategy_cls,
        baseline_preset=baseline_preset,
        variant_preset=variant_preset,
        split=split,
        baseline_config=baseline_config,
        variant_config=variant_config,
        contract_hash=contract_hash,
    )


def _build_run(
    spec: Any,
    setup: _StrictSetup,
    *,
    snapshot: Any,
    baseline: dict[str, Any],
    variant: dict[str, Any],
    baseline_attribution: dict[str, Any] | None,
    variant_attribution: dict[str, Any] | None,
) -> _StrictRun:
    return _StrictRun(
        spec=spec,
        strategy_id=setup.strategy_id,
        strategy_cls=setup.strategy_cls,
        baseline_preset=setup.baseline_preset,
        variant_preset=setup.variant_preset,
        split=setup.split,
        snapshot=snapshot,
        baseline=baseline,
        variant=variant,
        baseline_config=setup.baseline_config,
        contract_hash=setup.contract_hash,
        baseline_attribution=baseline_attribution,
        variant_attribution=variant_attribution,
    )


def run_strict_ablation(spec: Any) -> dict[str, Any]:
    """Run the baseline and its declared source-interval variant on one snapshot.

    In-process entry for a dedicated CLI process.  It swaps the process-wide
    market/calendar/strategy singletons for each replay, so a long-lived server
    must not call it directly; the Web admission rejects the strict mode until
    this entry is wired through ``process_runner.run_isolated``.
    """
    from quantide.service.research_cli import _ensure_data

    setup = _prepare_strict(spec)
    _ensure_data()
    snapshot, directory = materialize_signed_market(
        setup.strategy_cls,
        setup.baseline_config,
        start=spec.start,
        end=spec.end,
        data_home=spec.data_home,
        expected_digest=spec.expected_snapshot,
    )
    try:
        baseline, baseline_trace, variant, variant_trace = _run_both(
            strategy_id=setup.strategy_id,
            baseline_preset=setup.baseline_preset,
            variant_preset=setup.variant_preset,
            baseline_config=setup.baseline_config,
            variant_config=setup.variant_config,
            spec=spec,
            directory=directory,
            digest=snapshot.digest,
        )
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    run = _build_run(
        spec,
        setup,
        snapshot=snapshot,
        baseline=baseline,
        variant=variant,
        baseline_attribution=baseline_trace,
        variant_attribution=variant_trace,
    )
    report = _strict_report(spec, run)
    _record_strict_association(report)
    return report


def _strict_run_ref(payload: dict[str, Any]) -> dict[str, str]:
    """Return the trusted run reference the reader re-checks by id."""
    return {
        "portfolio_id": str(payload.get("portfolio_id") or ""),
        "preset_id": str(payload.get("preset_id") or ""),
        "model_ref": str(payload.get("model_ref") or ""),
    }


def _record_strict_association(report: dict[str, Any]) -> None:
    """Attach the finished report's verified attribution to both real runs.

    Both executed portfolios already carry an immutable feature-audit binding;
    this reuses that binding to store the trusted ``experiment_id`` + verified
    ``attribution`` so the existing ``/strategy/backtest/{portfolio_id}`` report
    can read it read-only.  A run without a binding is skipped, never invented.
    """
    from quantide.service.factor_audit import record_strict_attribution

    experiment_id = str(report.get("experiment_id") or "")
    attribution = report.get("attribution")
    if not experiment_id or not isinstance(attribution, dict):
        return
    if not isinstance(attribution.get("sides"), dict):
        return
    variants = report.get("variants") or []
    runs = {
        "baseline": _strict_run_ref(report.get("baseline") or {}),
        "variant": _strict_run_ref(variants[0] if variants else {}),
    }
    for role, run in runs.items():
        portfolio_id = run["portfolio_id"]
        if not portfolio_id:
            continue
        record_strict_attribution(
            portfolio_id,
            experiment_id=experiment_id,
            role=role,
            attribution=attribution,
            runs=runs,
        )


__all__ = ["run_strict_ablation"]
