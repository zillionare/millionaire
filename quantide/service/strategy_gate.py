"""Simulation gate: admit a strategy to paper trading only on its current PASS.

A verdict is bound to the identity the replay actually runs under: the strategy
class and its source, the canonical effective config (engine defaults merged
under the config actually run), the preset selector, the requested window, the
selected factors and their source intervals, the label and alignment rules, and
the **content signature of the local market the replay reads** (warm-up
included).  Editing the strategy, its parameters, the range, the factor set or a
single local bar therefore turns an old ``PASS`` into ``STALE``.

Evidence is scoped to its market.  A verdict produced on the committed sample
set carries a ``sample:`` data hash and can never clear the gate for a real
local market; only a verdict whose data hash equals the *current* local snapshot
digest admits paper trading. The daily, closed 30-minute, and monthly markets
are signed separately (``local-daily:`` / ``local-30m:`` / ``local-monthly:``),
so their verdicts can never authorise each other. Unsupported intervals stay
``INCONCLUSIVE`` with the gap named, and their backtests still run.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from quantide.data.datasets.wind_tunnel import Status
from quantide.service.factor_presets import (
    FactorPreset,
    class_interval,
    resolve_preset_selection,
    resolve_strategy,
)
from quantide.service.local_market_snapshot import (
    LocalMarketFrames,
    LocalMarketIncomplete,
    is_local_digest,
    read_local_store_market,
)
from quantide.service.research_backtest import backtest_config_for_class
from quantide.service.risk_programs import (
    ALLOW_SAME_BAR_REPURCHASE_KEY,
    RISK_PROGRAMS_KEY,
    normalize_risk_programs,
)
from quantide.service.runtime_models import BacktestRun
from quantide.service.strategy_reports import record_report, report_from_dict
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyDeclaration,
    StrategyWindTunnelReport,
    TunnelInputs,
    TunnelScope,
    badge_for,
    badge_label,
    declaration_from_class,
    evaluate_strategy,
    scope_fingerprint,
)

PRODUCTION_DATA_GAP = (
    "工作台只跑离线样本，样本结论不能授权实际行情；"
    "请使用策略列表中的策略验证或 millionaire strategy check --backtest <id> "
    "完成验证后再转入仿真。"
)
LOCAL_REPLAY_GAP = "该周期的本地行情重放尚未接入；只能使用离线样本证据，不能授权仿真。"
#: Intervals whose local market can be signed and replayed in an isolated child.
LOCAL_REPLAY_INTERVALS = frozenset({"1d", "30m", "1M"})
WARMUP_SESSIONS = 80


def supports_local_replay(interval: str) -> bool:
    """Return whether the interval has a wired local signed replay."""
    return interval in LOCAL_REPLAY_INTERVALS


class TunnelToolError(RuntimeError):
    """A tunnel request that cannot run; ``code`` is the stable tool error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class GateVerdict:
    strategy_id: str
    preset_id: str | None
    start: str
    end: str
    badge: Status
    reason: str
    fingerprint: str = ""
    data_hash: str = ""
    cutoffs: tuple[str, ...] = ()

    @property
    def paper_eligible(self) -> bool:
        return self.badge is Status.PASS

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "preset_id": self.preset_id,
            "start": self.start,
            "end": self.end,
            "badge": self.badge.value,
            "reason": self.reason,
            "fingerprint": self.fingerprint,
            "data_hash": self.data_hash,
            "paper_eligible": self.paper_eligible,
        }


# ------------------------------------------------------------------- identity


def _resolved_initial_cash(config: dict[str, Any], initial_cash: float | None = None) -> float:
    raw = config.get("initial_cash")
    try:
        parsed = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        parsed = 0.0
    if parsed > 0:
        return parsed
    if initial_cash is not None and float(initial_cash) > 0:
        return float(initial_cash)
    return 1_000_000.0


def canonical_config(strategy_cls: Any, config: dict[str, Any] | None) -> dict[str, Any]:
    """Merge engine defaults under ``config``, pin the interval and normalise JSON types."""
    from quantide.service.backtest_params import normalize_fee_keys

    default_fn = getattr(strategy_cls, "default_config", None)
    defaults = default_fn() if callable(default_fn) else getattr(strategy_cls, "PARAMS", {})
    # R-04/N-6: normalize default and override maps separately before merging so
    # canonical user keys win cleanly while conflicting aliases in either raise.
    merged = normalize_fee_keys(dict(defaults or {}))
    merged.update(normalize_fee_keys(config))
    merged["bar_interval"] = class_interval(strategy_cls)
    normalised: dict[str, Any] = json.loads(json.dumps(merged, sort_keys=True, default=str))
    return normalised


def canonical_backtest_config(
    strategy_cls: Any,
    config: dict[str, Any] | None,
    *,
    initial_cash: float | None = None,
) -> dict[str, Any]:
    """Canonical config shared by wind-tunnel replay and paper deploy verification."""
    merged = canonical_config(strategy_cls, config)
    merged["initial_cash"] = _resolved_initial_cash(merged, initial_cash)
    return merged


#: Decision/universe/sizing keys a strategy may read even when omitted from ``PARAMS``.
#: Kept for documentation; :func:`strategy_params` now signs the whole config.
_STRATEGY_EXTRA_KEYS: tuple[str, ...] = (
    "features",
    "label_kind",
    "horizon",
    "invest",
    "invest_amount",
    "custom_assets",
    "symbols",
    "universe",
    "symbol",
    "pool",
    "universe_filter",
    "use_alpha_exit",
    "live_min_quote_coverage",
    "seed",
)

#: Keys that only affect presentation/persistence, never a decision (R-04).
_PRESENTATION_KEYS: frozenset[str] = frozenset({"benchmark", "save_logs", "desc", "portfolio_name"})

#: Execution/fee/risk keys signed by :func:`execution_spec_for`, not here.  Signing
#: them in both places would make a deploy-time fee default injected by the form
#: look like a strategy change (R-04); the execution contract still signs them.
_EXECUTION_KEYS: frozenset[str] = frozenset(
    {
        "fill_mode",
        "fill_timing",
        "cheat_on_close",
        "cheat_on_close_lead_minutes",
        "slippage",
        "slippage_pct",
        "auction_epsilon",
        "commission",
        "stamp_duty",
        "stamp_tax",
        "transfer_fee",
        "min_commission",
        "initial_cash",
        "risk_programs",
        "allow_same_bar_repurchase",
    }
)


def strategy_params(strategy_cls: Any, config: dict[str, Any] | None) -> dict[str, Any]:
    """Return the config that defines this strategy's decisions.

    R-04: the whole canonical config is signed, minus presentation-only keys and
    the execution/fee/risk keys that :func:`execution_spec_for` already signs.  A
    decision key a strategy reads but that is neither in ``PARAMS`` nor in the old
    allow-list (for example ``max_universe_size``) now changes the fingerprint.
    ``bar_interval`` is signed separately in the fingerprint.
    """
    merged = canonical_config(strategy_cls, config)
    keys = set(merged) - _PRESENTATION_KEYS - _EXECUTION_KEYS - {"bar_interval"}
    return {key: merged[key] for key in sorted(keys) if key in merged}


def execution_spec_for(
    strategy_cls: Any,
    config: dict[str, Any] | None,
    *,
    initial_cash: float | None = None,
) -> dict[str, Any]:
    """Canonical matching, slippage, fee, risk and capital contract consumed by S2–S5/paper."""
    from quantide.service.backtest_params import resolve_fee_config

    merged = canonical_backtest_config(strategy_cls, config, initial_cash=initial_cash)
    from quantide.service.backtest_options import resolve_trusted_execution

    plan = resolve_trusted_execution(merged, strategy_cls)
    fees = resolve_fee_config(merged)
    raw_risks = merged.get(RISK_PROGRAMS_KEY) or []
    try:
        risks = normalize_risk_programs(
            raw_risks,
            host_strategy_cls=strategy_cls,
            frame_type=class_interval(strategy_cls),
        )
    except Exception:
        risks = list(raw_risks) if isinstance(raw_risks, list) else []
    return {
        "fill_mode": plan.mode,
        "fill_variant": plan.variant,
        "fill_queued": bool(plan.queued),
        "fill_explicit": bool(plan.explicit),
        "decision_time": f"{plan.decision_time[0]:02d}:{plan.decision_time[1]:02d}",
        "decision_lead_minutes": plan.lead_minutes,
        "slippage": round(fees["slippage"], 12),
        "auction_epsilon": round(fees["auction_epsilon"], 12),
        "commission": round(fees["commission"], 12),
        "stamp_duty": round(fees["stamp_duty"], 12),
        "transfer_fee": round(fees["transfer_fee"], 12),
        "min_commission": round(fees["min_commission"], 12),
        "initial_cash": round(float(merged["initial_cash"]), 6),
        "risk_programs": risks,
        "allow_same_bar_repurchase": bool(merged.get(ALLOW_SAME_BAR_REPURCHASE_KEY, True)),
    }


def paper_execution_gap(strategy_cls: Any, config: dict[str, Any] | None) -> str | None:
    """Refuse when paper simulation cannot align with the backtest's timing.

    The admission rules (including the trusted built-in 30m close plan) live in
    :mod:`quantide.service.paper_admission` so this module stays within its size
    budget.  The public 30m ``cheat_on_close`` guard itself is unchanged.
    """
    from quantide.service.paper_admission import paper_execution_gap as _gap

    return _gap(strategy_cls, config)


def config_for_run(
    strategy_id: str, strategy_cls: Any, preset: FactorPreset | None = None
) -> dict[str, Any]:
    """Return the config a check or a default backtest of ``strategy_cls`` runs with."""
    return canonical_backtest_config(
        strategy_cls, backtest_config_for_class(strategy_id, strategy_cls, preset, None)
    )


def declaration_for_config(strategy_cls: Any, config: dict[str, Any]) -> StrategyDeclaration:
    """Return the S1 declaration whose fingerprinted params are the config actually run.

    Only keys that shape the strategy's own decisions are fingerprinted, so a
    fee, cash or benchmark change does not masquerade as a new strategy while a
    parameter change does.
    """
    return dataclasses.replace(
        declaration_from_class(strategy_cls), params=strategy_params(strategy_cls, config)
    )


def _strategy_id(strategy_cls: Any) -> str:
    return str(getattr(strategy_cls, "STRATEGY_ID", "") or strategy_cls.__name__)


def selected_features(strategy_cls: Any, config: dict[str, Any]) -> tuple[str, ...]:
    """Return the exact factor IDs the run resolves to, matching strategy execution."""
    from quantide.factors.catalog import resolve_feature_selection

    requested = config.get("features")
    interval = class_interval(strategy_cls)
    internal = getattr(strategy_cls, "INTERNAL_FEATURES", ())
    if internal and requested and tuple(requested) == internal:
        # Model-native inputs keep their original order even if plugin names collide.
        return tuple(str(item) for item in requested)
    if not requested:
        defaults = getattr(strategy_cls, "DEFAULT_FEATURES", None)
        if defaults is not None:
            return tuple(str(item) for item in defaults)
        if not getattr(strategy_cls, "SUPPORTS_FEATURE_SELECTION", False):
            return ()
    try:
        return tuple(resolve_feature_selection(requested, interval))
    except Exception:
        return tuple(str(item) for item in requested or ())


def feature_intervals(feature_ids: tuple[str, ...]) -> dict[str, str]:
    """Map each factor to its source interval, as the fingerprint contract requires."""
    from quantide.factors.registry import factor_intervals_map

    return factor_intervals_map(feature_ids)


def feature_source_hashes(feature_ids: tuple[str, ...]) -> dict[str, str]:
    """Map each *user-authored* factor plugin to its source hash (R-01/D-48).

    A strategy that uses a user-authored factor plugin must go ``STALE`` when
    that plugin's body changes.  Built-in factors (including the five 30m
    factors exposed through the plugin contract) are framework code, so they are
    excluded: the fingerprint does not hash them.
    """
    from quantide.factors.plugins import discover_factor_plugins, is_builtin_plugin

    by_id = discover_factor_plugins().by_id
    hashes: dict[str, str] = {}
    for factor in feature_ids:
        plugin = by_id(factor)
        if plugin is not None and not is_builtin_plugin(plugin) and plugin.source_hash:
            hashes[factor] = plugin.source_hash
    return hashes


def label_spec_for(strategy_cls: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Return the label definition the run trains against, per the interval contract."""
    from quantide.strategies.example._ml_intraday_labels import ReturnLabelSpec

    interval = class_interval(strategy_cls)
    if interval in {"30m", "1d"}:
        return {
            **ReturnLabelSpec().as_dict(),
            "label_kind": str(config.get("label_kind") or "raw_return"),
        }
    return {"kind": "cross_section_rank", "transform": "cs_rank", "label_kind": "cs_rank"}


def alignment_rules_for(
    strategy_cls: Any,
    cutoffs: tuple[dt.date | dt.datetime, ...],
    feature_intervals_map: dict[str, str] | None = None,
) -> dict[str, str]:
    from quantide.factors.registry import cross_interval_alignment_rule

    interval = class_interval(strategy_cls)
    rules = {
        "cutoffs": ",".join(value.isoformat() for value in cutoffs),
        "interval": interval,
        "alignment_rule": cross_interval_alignment_rule(interval, feature_intervals_map or {}),
    }
    if interval == "1M":
        # 1M preset factors deferred to v0.6 (pending maintainer confirmation).
        rules.update(
            decision="actual_month_end_only",
            execution="next_open",
            execution_time="09:30",
            calendar="signed_month_end_and_next_session",
        )
    return rules


# ------------------------------------------------------------------ market read


#: Config keys naming an explicit universe.  ``pool`` is the rule templates'
#: name for the same thing; it is not in the shared ``config_symbols`` list
#: because live runtime code reads it separately.
_UNIVERSE_KEYS: tuple[str, ...] = (
    "symbols",
    "universe",
    "symbol",
    "asset",
    "assets",
    "signal_asset",
    "security",
    "securities",
    "pool",
    "custom_assets",
)


def local_universe(
    strategy_cls: Any, config: dict[str, Any], frames: LocalMarketFrames | None = None
) -> tuple[str, ...] | None:
    """Return the explicit local universe, or ``None`` when the store defines it.

    A configured ``custom_assets``/``pool``/``universe`` list is signed exactly;
    otherwise the universe is every name the store fully covers in the window,
    which the gate and the replay both derive from content.
    """
    del strategy_cls, frames
    for key in _UNIVERSE_KEYS:
        value = config.get(key)
        if isinstance(value, str):
            items = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            items = [str(item).strip() for item in value if str(item).strip()]
        else:
            continue
        if items:
            return tuple(sorted(set(items)))
    return None


def declared_warmup_sessions(
    strategy_cls: Any, interval: str, config: dict[str, Any] | None = None
) -> int:
    """Return warm-up sessions declared on the strategy or effective config (N-11)."""
    defaults = getattr(strategy_cls, "PARAMS", {}) or {}
    eff = {**defaults, **(config or {})} if isinstance(defaults, dict) else dict(config or {})
    raw_warmup = eff.get("warmup_sessions")
    declared = int(
        (raw_warmup if raw_warmup is not None else getattr(strategy_cls, "WARMUP_SESSIONS", 0)) or 0
    )
    lookback = int(eff.get("lookback") or getattr(strategy_cls, "LOOKBACK", 0) or 0)
    declared = max(declared, lookback)
    if interval == "30m":
        bars = int(eff.get("train_window_bars") or 0)
        if bars > 0:
            declared = max(declared, bars // 8 + 20)
    elif interval == "1d":
        window = int(eff.get("train_window") or 0)
        if window > 0:
            declared = max(declared, window + 35)
    elif interval == "1M":
        days = int(
            eff.get("history_trading_days") or getattr(strategy_cls, "HISTORY_TRADING_DAYS", 0) or 0
        )
        declared = max(declared, days)
    return max(0, declared)


def read_market_for(
    strategy_cls: Any,
    config: dict[str, Any],
    *,
    start: dt.date,
    end: dt.date,
    data_home: str | Path | None = None,
) -> LocalMarketFrames:
    """Read and sign the local market one replay of this identity would read."""
    from quantide.config.settings import get_data_home
    from quantide.service.local_market_rules import index_weight_requirements

    home = data_home or get_data_home()
    assets = local_universe(strategy_cls, config)
    interval = class_interval(strategy_cls)
    warmup_sessions = declared_warmup_sessions(strategy_cls, interval, config)
    req_iw, index_codes = index_weight_requirements(strategy_cls, config, assets)
    if interval == "30m":
        from quantide.service.local_minute_snapshot import (
            read_local_store_minute_market,
        )

        return read_local_store_minute_market(
            home,
            assets=assets,
            start=start,
            end=end,
            warmup_sessions=warmup_sessions,
            require_index_weight=req_iw,
            index_codes=index_codes,
        )
    return read_local_store_market(
        home,
        assets=assets,
        start=start,
        end=end,
        warmup_sessions=warmup_sessions,
        interval=interval,
        require_index_weight=req_iw,
        index_codes=index_codes,
    )


def local_cutoffs(
    frames: LocalMarketFrames,
    *,
    start: dt.date,
    end: dt.date,
    count: int = 1,
) -> tuple[dt.date | dt.datetime, ...]:
    """Interior truncation points inside the requested window, from signed content.

    Daily runs cut between sessions; a 30m run cuts at a closed bar timestamp, so
    the shock starts strictly after that slot rather than after the whole day.
    """
    from quantide.audit.cutoffs import interior_cutoffs

    if frames.snapshot.interval == "30m":
        values: list[dt.date | dt.datetime] = [
            dt.datetime.fromisoformat(value)
            for value in frames.snapshot.slots
            if start <= dt.datetime.fromisoformat(value).date() <= end
        ]
    elif frames.snapshot.interval == "1M":
        from quantide.service.monthly_bars import monthly_grid

        values = [
            day
            for day in monthly_grid(frames.calendar["date"].to_list()).values()
            if start <= day <= end
        ]
    else:
        values = [day for day in frames.snapshot.session_dates if start <= day <= end]
    return tuple(value for value in interior_cutoffs(values, count) if start < _day(value) <= end)


def _day(value: dt.date | dt.datetime) -> dt.date:
    return value.date() if isinstance(value, dt.datetime) else value


def scope_for_local(
    strategy_cls: Any,
    config: dict[str, Any],
    frames: LocalMarketFrames,
    *,
    preset_id: str | None,
    cutoffs: tuple[dt.date | dt.datetime, ...] = (),
) -> TunnelScope:
    """Build the fingerprint scope for a signed local market."""
    features = selected_features(strategy_cls, config)
    intervals = feature_intervals(features)
    return TunnelScope(
        start=frames.snapshot.window_start,
        end=frames.snapshot.end,
        preset_id=preset_id,
        data_hash=frames.snapshot.digest,
        feature_ids=features,
        feature_intervals=intervals,
        feature_source_hashes=feature_source_hashes(features),
        label_spec=label_spec_for(strategy_cls, config),
        alignment_rules=alignment_rules_for(strategy_cls, cutoffs, intervals),
        execution_spec=execution_spec_for(strategy_cls, config),
    )


# ------------------------------------------------------------------- checking


def run_class_check(
    strategy_cls: Any,
    *,
    strategy_id: str,
    preset_id: str | None,
    start: dt.date | None,
    end: dt.date | None,
    data_home: str | Path | None = None,
) -> StrategyWindTunnelReport:
    """Run S1–S5 on the *local* market for one class and store the verdict.

    A local run signs the store first, materialises exactly those bytes and
    replays them in an isolated child.  The verdict's data hash is the local
    digest, so only this exact content can be admitted to paper trading later.
    A period whose local replay is not wired raises ``TunnelToolError`` rather
    than falling back to sample evidence.
    """
    if not supports_local_replay(class_interval(strategy_cls)):
        raise TunnelToolError("local_replay_unavailable", LOCAL_REPLAY_GAP)
    config = config_for_run(strategy_id, strategy_cls, _resolve_preset(preset_id))
    return _run_local_check_for(
        strategy_cls,
        config=config,
        preset_id=preset_id,
        start=start,
        end=end,
        data_home=data_home,
    )


def resolve_backtest_identity(portfolio_id: str) -> tuple[BacktestRun, Any, dict[str, Any]]:
    """Load a completed backtest and its canonical effective config from trusted storage."""
    from quantide.core.intervals import normalize_interval
    from quantide.service.strategy_runtime import strategy_runtime_manager

    run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
    if run is None:
        raise TunnelToolError("backtest_not_found", f"回测记录不存在：{portfolio_id}")
    if run.status != "finished":
        raise TunnelToolError(
            "backtest_incomplete",
            f"回测状态为 {run.status}，只有已完成的回测才能发起策略验证",
        )
    try:
        strategy_cls = resolve_strategy(run.strategy_name)
    except ValueError as exc:
        raise TunnelToolError(
            "strategy_not_found", f"找不到策略 {run.strategy_name}：{exc}"
        ) from exc
    if normalize_interval(run.interval) != class_interval(strategy_cls):
        raise TunnelToolError(
            "interval_mismatch",
            f"持久化回测周期 {run.interval!r} 与策略声明 {class_interval(strategy_cls)!r} 不一致",
        )
    effective = canonical_backtest_config(strategy_cls, run.config, initial_cash=run.initial_cash)
    return run, strategy_cls, effective


def run_backtest_check(
    portfolio_id: str,
    *,
    data_home: str | Path | None = None,
) -> StrategyWindTunnelReport:
    """Re-check one completed backtest on local market data using its persisted config."""
    run, strategy_cls, effective = resolve_backtest_identity(portfolio_id)
    start = dt.date.fromisoformat(str(run.start_date))
    end = dt.date.fromisoformat(str(run.end_date))
    return _run_local_check_for(
        strategy_cls,
        config=effective,
        preset_id=run.preset_id or None,
        start=start,
        end=end,
        data_home=data_home,
    )


def _run_local_check_for(
    strategy_cls: Any,
    *,
    config: dict[str, Any],
    preset_id: str | None,
    start: dt.date | None,
    end: dt.date | None,
    data_home: str | Path | None,
) -> StrategyWindTunnelReport:
    from quantide.service.strategy_engine import build_local_bundle

    if not supports_local_replay(class_interval(strategy_cls)):
        raise TunnelToolError("local_replay_unavailable", LOCAL_REPLAY_GAP)
    gap = paper_execution_gap(strategy_cls, config)
    if gap is not None:
        raise TunnelToolError("paper_execution_gap", gap)
    if start is None or end is None:
        raise TunnelToolError("window_required", "本地重检需要明确的 --start 与 --end")
    try:
        frames = read_market_for(strategy_cls, config, start=start, end=end, data_home=data_home)
    except LocalMarketIncomplete as exc:
        message = f"本地行情不完整，不能作为仿真依据：{exc}"
        raise TunnelToolError("market_incomplete", message) from exc
    report = _report_for_frames(strategy_cls, config, frames, preset_id, build_local_bundle)
    record_report(report)
    return report


def _report_for_frames(
    strategy_cls: Any,
    config: dict[str, Any],
    frames: LocalMarketFrames,
    preset_id: str | None,
    build_local_bundle: Any,
) -> StrategyWindTunnelReport:
    """Materialise the signed frames in a scratch directory and replay them."""
    import shutil
    import tempfile

    scratch = Path(tempfile.mkdtemp(prefix="strategy-gate-"))
    try:
        bundle = build_local_bundle(strategy_cls, frames, scratch, config=config)
        return _replay_local(strategy_cls, config, frames, bundle, preset_id)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _replay_local(
    strategy_cls: Any,
    config: dict[str, Any],
    frames: LocalMarketFrames,
    bundle: Any,
    preset_id: str | None,
) -> StrategyWindTunnelReport:
    """Evaluate S1–S5 on the materialised bundle's real-engine runners."""
    scope = scope_for_local(
        strategy_cls, config, frames, preset_id=preset_id, cutoffs=bundle.cutoffs
    )
    return evaluate_strategy(
        declaration=declaration_for_config(strategy_cls, config),
        inputs=TunnelInputs(
            smoke=lambda _s, _e: bundle.smoke(),
            future=lambda cutoff: bundle.future(cutoff),
            account=bundle.account,
            rerun=bundle.rerun,
            cutoffs=bundle.cutoffs,
        ),
        scope=scope,
    )


def _resolve_preset(preset_id: str | None) -> FactorPreset | None:
    try:
        return resolve_preset_selection(preset_id) if preset_id else None
    except ValueError as exc:
        raise TunnelToolError("preset_invalid", str(exc)) from exc


# -------------------------------------------------------------------- verdict


def current_verdict(
    strategy_cls: Any,
    *,
    config: dict[str, Any] | None,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
    initial_cash: float | None = None,
    data_home: str | Path | None = None,
) -> GateVerdict:
    """Return the gate verdict for one backtest identity against the live market.

    When ``config`` is provided (for a persisted backtest or deploy check), the
    identity comes strictly from that config without re-reading presets on disk.
    """
    strategy_id = _strategy_id(strategy_cls)
    if not supports_local_replay(class_interval(strategy_cls)):
        return _gate_verdict(
            strategy_id, preset_id, start, end, badge=Status.INCONCLUSIVE, reason=LOCAL_REPLAY_GAP
        )
    if config is None:
        defaults = config_for_run(strategy_id, strategy_cls, _resolve_preset(preset_id))
        effective = canonical_backtest_config(strategy_cls, defaults, initial_cash=initial_cash)
    else:
        effective = canonical_backtest_config(strategy_cls, config, initial_cash=initial_cash)
    gap = paper_execution_gap(strategy_cls, effective)
    if gap is not None:
        return _gate_verdict(
            strategy_id, preset_id, start, end, badge=Status.INCONCLUSIVE, reason=gap
        )
    try:
        frames = read_market_for(strategy_cls, effective, start=start, end=end, data_home=data_home)
    except LocalMarketIncomplete as exc:
        return _gate_verdict(
            strategy_id,
            preset_id,
            start,
            end,
            badge=Status.INCONCLUSIVE,
            reason=f"本地行情不完整，无法确认仿真依据：{exc}",
        )
    return _market_verdict(strategy_cls, effective, frames, preset_id, start, end)


def _gate_verdict(
    strategy_id: str,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
    *,
    badge: Status,
    reason: str,
    fingerprint: str = "",
    data_hash: str = "",
    cutoffs: tuple[str, ...] = (),
) -> GateVerdict:
    """Build one verdict; the identity and range are always the requested ones."""
    return GateVerdict(
        strategy_id=strategy_id,
        preset_id=preset_id,
        start=start.isoformat(),
        end=end.isoformat(),
        badge=badge,
        reason=reason,
        fingerprint=fingerprint,
        data_hash=data_hash,
        cutoffs=cutoffs,
    )


def _market_verdict(
    strategy_cls: Any,
    effective: dict[str, Any],
    frames: LocalMarketFrames,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
) -> GateVerdict:
    """Compare today's fingerprint and data hash with the stored verdict."""
    from quantide.service.strategy_reports import load_report

    cutoffs = local_cutoffs(frames, start=start, end=end)
    scope = scope_for_local(
        strategy_cls,
        effective,
        frames,
        preset_id=preset_id,
        cutoffs=cutoffs,
    )
    cutoff_texts = tuple(c.isoformat() for c in cutoffs)
    fingerprint = scope_fingerprint(declaration_for_config(strategy_cls, effective), scope)
    strategy_id = _strategy_id(strategy_cls)
    report_dict = load_report(
        strategy_id,
        preset_id=preset_id,
        start=frames.snapshot.window_start.isoformat(),
        end=frames.snapshot.end.isoformat(),
        fingerprint=fingerprint,
    )
    if report_dict is None:
        return _gate_verdict(
            strategy_id,
            preset_id,
            start,
            end,
            badge=Status.UNVERIFIED,
            reason=(
                "这个策略、预设与区间还没有在本地行情上通过策略验证；"
                "请先运行 millionaire strategy check"
            ),
            fingerprint=fingerprint,
            data_hash=frames.snapshot.digest,
            cutoffs=cutoff_texts,
        )
    stored_hash = str(report_dict.get("data_hash") or "")
    if stored_hash != frames.snapshot.digest:
        return _gate_verdict(
            strategy_id,
            preset_id,
            start,
            end,
            badge=Status.STALE,
            reason=_stale_reason(stored_hash),
            fingerprint=fingerprint,
            data_hash=frames.snapshot.digest,
            cutoffs=cutoff_texts,
        )
    badge = badge_for(report_from_dict(report_dict), current_fingerprint=fingerprint)
    return _gate_verdict(
        strategy_id,
        preset_id,
        start,
        end,
        badge=badge,
        reason="" if badge is Status.PASS else _badge_reason(badge),
        fingerprint=fingerprint,
        data_hash=frames.snapshot.digest,
        cutoffs=cutoff_texts,
    )


def _stale_reason(stored_hash: str) -> str:
    if is_local_digest(stored_hash):
        return "本地行情内容已变化，旧结论失效；请重新运行 millionaire strategy check"
    return "旧结论来自离线样本，不能授权实际行情；请在本地行情上重新运行 millionaire strategy check"


def _badge_reason(badge: Status) -> str:
    if badge is Status.STALE:
        return (
            "策略源码、配置、因子、标签或对齐规则已变化，旧结论失效；"
            "请重新运行 millionaire strategy check"
        )
    return (
        f"本地行情上的策略验证结果为 {badge_label(badge)}（{badge.value}），当前不能转入仿真。"
        "请查看报告中的首个差异并修复后重跑 millionaire strategy check"
    )


def require_backtest_paper_gate(run: BacktestRun, config: dict[str, Any] | None) -> GateVerdict:
    """Gate the paper deployment of one persisted backtest.

    Deployment is *not* gated on an exact-run local S1–S5 PASS.  It requires a
    finished backtest, a resolvable strategy, the implementation's qualification
    (a release-qualified built-in, or a user/external strategy holding one
    matching structural-identity PASS) and a legal execution model.  Changing a
    legal range, capital, fees, ordinary parameters or refreshing market data
    does not require re-running ``strategy check``.
    """
    try:
        strategy_cls = resolve_strategy(run.strategy_name)
    except ValueError as exc:
        raise SimulationGateError(
            f"找不到策略「{run.strategy_name}」，无法核对策略验证结果：{exc}"
        ) from exc
    from quantide.service.strategy_deploy_gate import require_backtest_paper_deploy

    return cast(GateVerdict, require_backtest_paper_deploy(strategy_cls, run, config))


def deploy_gate_verdict(
    strategy_cls: Any,
    *,
    config: dict[str, Any] | None,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
    initial_cash: float | None = None,
) -> GateVerdict:
    """Return the deploy gate state (see :mod:`quantide.service.strategy_deploy_gate`).

    Avoids the local-market S1–S5 replay: qualification is the structural
    implementation identity and legality reuses the paper execution-model check.
    """
    from quantide.service.strategy_deploy_gate import deploy_verdict
    from quantide.service.strategy_qualification import qualification_for

    effective = canonical_backtest_config(strategy_cls, config, initial_cash=initial_cash)
    return cast(
        GateVerdict,
        deploy_verdict(
            strategy_id=_strategy_id(strategy_cls),
            preset_id=preset_id,
            start=start,
            end=end,
            qualification=qualification_for(strategy_cls, config=effective),
            execution_gap=paper_execution_gap(strategy_cls, effective),
        ),
    )


def require_implementation_qualified(
    strategy_cls: Any, config: dict[str, Any] | None = None
) -> None:
    """Fail closed unless this implementation's qualification is current.

    Identity-only: it never reads the local market.  It is the gate the deploy
    and restart paths rely on; it does not require an exact-run S1–S5 report.
    """
    from quantide.service.strategy_qualification import qualification_for, require_qualified

    require_qualified(_strategy_id(strategy_cls), qualification_for(strategy_cls, config=config))


def backtest_gate_badge(
    strategy_cls: Any,
    *,
    config: dict[str, Any] | None,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
    initial_cash: float | None = None,
) -> GateVerdict:
    """Return the informational deploy-gate badge for a backtest report."""
    return deploy_gate_verdict(
        strategy_cls,
        config=config,
        preset_id=preset_id,
        start=start,
        end=end,
        initial_cash=initial_cash,
    )


__all__ = [
    "LOCAL_REPLAY_GAP",
    "PRODUCTION_DATA_GAP",
    "GateVerdict",
    "TunnelToolError",
    "backtest_gate_badge",
    "canonical_backtest_config",
    "canonical_config",
    "config_for_run",
    "current_verdict",
    "declaration_for_config",
    "deploy_gate_verdict",
    "execution_spec_for",
    "feature_intervals",
    "feature_source_hashes",
    "label_spec_for",
    "local_universe",
    "paper_execution_gap",
    "read_market_for",
    "require_backtest_paper_gate",
    "require_implementation_qualified",
    "resolve_backtest_identity",
    "run_backtest_check",
    "run_class_check",
    "scope_for_local",
    "selected_features",
]
