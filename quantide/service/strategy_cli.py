"""CLI handlers for the strategy command family.

``strategy init`` writes a template-derived file into the user strategy
directory; ``strategy check`` runs the S1–S5 wind tunnel and emits the shared
envelope; ``strategy list`` reports every discovered strategy with its badge and
whether the simulation gate would admit it.
"""

from __future__ import annotations

import datetime as dt
from argparse import Namespace
from pathlib import Path
from typing import Any

from quantide.config.settings import get_strategy_dir
from quantide.service.cli_exit import STATUS_EXIT
from quantide.service.research_cli import envelope
from quantide.service.strategy_gate import (
    TunnelToolError,
    config_for_run,
    declaration_for_config,
    deploy_gate_verdict,
    resolve_backtest_identity,
    run_backtest_check,
    run_class_check,
)
from quantide.service.strategy_wind_tunnel import (
    Status,
    StrategyDeclaration,
    StrategyWindTunnelReport,
    TunnelInputs,
    TunnelScope,
    badge_for,
    badge_label,
    declaration_from_class,
    evaluate_strategy,
    may_enter_paper,
    real_engine_inputs,
    unverified_report,
)
from quantide.strategies.templates import TEMPLATE_NAMES, template_source


def _strategy_dir(args: Namespace) -> Path:
    from quantide.config.output_paths import external_runtime_path

    override = getattr(args, "dir", None)
    return external_runtime_path(str(override) if override else get_strategy_dir())


#: Built-in strategy classes the CLI can check and list.
_BUILTIN_MODULES: dict[str, tuple[str, str]] = {
    "LightGBM1DStrategy": ("quantide.strategies.example.lightgbm_1d", "LightGBM1DStrategy"),
    "LightGBM30mStrategy": ("quantide.strategies.example.lightgbm_30m", "LightGBM30mStrategy"),
    "LightGBM1MStrategy": ("quantide.strategies.example.lightgbm_1m", "LightGBM1MStrategy"),
    "MonthlyMAStrategy": ("quantide.strategies.example.monthly_ma", "MonthlyMAStrategy"),
    "DualMAStrategy": ("quantide.strategies.example.dual_ma", "DualMAStrategy"),
    "Rule30mStrategy": ("quantide.strategies.templates.rule_30m", "Rule30mStrategy"),
    "RuleRotationStrategy": (
        "quantide.strategies.templates.rule_rotation",
        "RuleRotationStrategy",
    ),
}


def _load_classes() -> dict[str, type]:
    """Import each built-in strategy class so S1 can read its declaration."""
    import importlib

    classes: dict[str, type] = {}
    for name, (module_name, attribute) in _BUILTIN_MODULES.items():
        module = importlib.import_module(module_name)
        classes[name] = getattr(module, attribute)
    return classes


def init_strategy(args: Namespace) -> tuple[dict[str, Any], int]:
    """Write a template-derived strategy file into the strategy directory."""
    strategy_id = str(args.strategy_id)
    template = str(args.template)
    if template not in TEMPLATE_NAMES:
        raise ValueError(f"未知策略模板：{template}（可选：{', '.join(TEMPLATE_NAMES)}）")
    directory = _strategy_dir(args)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{strategy_id}.py"
    if target.exists():
        raise ValueError(f"{target} 已存在")
    target.write_text(template_source(template, strategy_id), encoding="utf-8")
    payload = envelope(
        "strategy.init",
        ok=True,
        status="OK",
        exit_code=0,
        data={"strategy_id": strategy_id, "template": template, "path": str(target)},
    )
    return payload, 0


def _declaration_for(name: str, classes: dict[str, type]) -> StrategyDeclaration:
    strategy_class = classes.get(name)
    if strategy_class is None:
        raise ValueError(f"找不到策略：{name}")
    return declaration_from_class(strategy_class)


def check_strategy(args: Namespace) -> tuple[dict[str, Any], int]:
    """Run S1–S5 over the requested market and store the verdict.

    ``--backtest <portfolio_id>`` reads the persisted config, preset and range
    from a completed backtest and replays the local store under that exact
    identity.  With a class name and ``--start/--end`` it replays the class
    defaults (and optional ``--preset``).  Omitting the range falls back to the
    offline sample set, whose verdict never authorises paper trading.
    """
    backtest_id = str(getattr(args, "backtest", None) or "").strip() or None
    name = str(getattr(args, "strategy", None) or "").strip() or None
    preset_id = str(getattr(args, "preset", None) or "") or None
    start = _date(getattr(args, "start", None))
    end = _date(getattr(args, "end", None))
    if backtest_id is not None:
        if any(item is not None for item in (name, preset_id, start, end)):
            raise ValueError("--backtest 不能与策略名、--preset、--start 或 --end 混用")
        report, verdict = _backtest_check(backtest_id)
        evidence = "local_market"
        return _check_payload(report, verdict, evidence=evidence, backtest_id=backtest_id)
    if not name:
        raise ValueError("请提供策略名或 --backtest <portfolio_id>")
    classes = _load_classes()
    strategy_class = classes.get(name)
    if strategy_class is None:
        raise ValueError(f"找不到策略：{name}")
    if (start is None) != (end is None):
        raise ValueError("--start 与 --end 必须同时提供，或在本地行情上重检时省略二者")
    if start and end:
        report = _local_check(strategy_class, name, preset_id, start, end)
        evidence = "local_market"
    else:
        report = _sample_check(strategy_class, name, preset_id, start, end)
        evidence = "offline_sample"
    verdict = _verdict_for(strategy_class, preset_id, report, start, end)
    return _check_payload(report, verdict, evidence=evidence)


def _check_payload(
    report: StrategyWindTunnelReport,
    verdict: Any,
    *,
    evidence: str,
    backtest_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    data: dict[str, Any] = {
        "strategy_id": report.strategy_id,
        "preset_id": report.preset_id,
        "run_id": report.run_id,
        "badge": badge_label(report.status),
        "start": report.start,
        "end": report.end,
        "checks": [check.as_dict() for check in report.checks],
        "first_difference": report.first_difference,
        "evidence": evidence,
        "data_hash": report.data_hash,
        "paper_eligible": verdict.paper_eligible,
        "paper_gate": verdict.reason,
        "qualification_fingerprint": report.qualification_fingerprint,
    }
    if backtest_id is not None:
        data["backtest_id"] = backtest_id
    payload = envelope(
        "strategy.check",
        ok=report.status is Status.PASS,
        status=report.status.value,
        exit_code=STATUS_EXIT[report.status],
        fingerprints={"strategy_fingerprint": report.fingerprint},
        data=data,
        diagnostics=_diagnostics(report),
    )
    return payload, STATUS_EXIT[report.status]


def _backtest_check(backtest_id: str) -> tuple[StrategyWindTunnelReport, Any]:
    try:
        run, strategy_class, effective = resolve_backtest_identity(backtest_id)
    except TunnelToolError as exc:
        raise ValueError(str(exc)) from exc
    start = dt.date.fromisoformat(str(run.start_date))
    end = dt.date.fromisoformat(str(run.end_date))
    preset_id = run.preset_id or None
    try:
        report = run_backtest_check(backtest_id)
    except TunnelToolError as exc:
        if exc.code in {"backtest_not_found", "backtest_incomplete", "strategy_not_found"}:
            raise ValueError(str(exc)) from exc
        gap_report = _gap_report(
            strategy_class,
            run.strategy_name,
            preset_id,
            start,
            end,
            str(exc),
            config=effective,
        )
        return gap_report, _sample_verdict(
            gap_report.strategy_id, preset_id, gap_report, reason=str(exc)
        )
    try:
        verdict = deploy_gate_verdict(
            strategy_class,
            config=effective,
            preset_id=preset_id,
            start=start,
            end=end,
            initial_cash=run.initial_cash,
        )
    except Exception as exc:
        verdict = _sample_verdict(
            report.strategy_id, preset_id, report, reason=f"无法核对仿真门禁：{exc}"
        )
    return report, verdict


def _local_check(
    strategy_class: type,
    name: str,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
) -> StrategyWindTunnelReport:
    """Run the local replay; an unavailable market is a refusal, not a fallback."""
    try:
        return run_class_check(
            strategy_class,
            strategy_id=name,
            preset_id=preset_id,
            start=start,
            end=end,
        )
    except TunnelToolError as exc:
        if exc.code == "preset_invalid":
            raise ValueError(str(exc)) from exc
        return _gap_report(strategy_class, name, preset_id, start, end, str(exc))


def _gap_report(
    strategy_class: type,
    name: str,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
    reason: str,
    *,
    config: dict[str, Any] | None = None,
) -> StrategyWindTunnelReport:
    """Report a local refusal with no fabricated checks and no PASS."""
    import hashlib

    from quantide.service.strategy_wind_tunnel import StrategyCheck

    resolved = config if config is not None else config_for_run(name, strategy_class, None)
    declaration = declaration_for_config(strategy_class, resolved)
    gap = StrategyCheck("S0.local_replay", True, Status.INCONCLUSIVE, reason)
    fingerprint = hashlib.sha256(
        f"{declaration.strategy_id}|local-unavailable|{start.isoformat()}|{end.isoformat()}".encode()
    ).hexdigest()
    return StrategyWindTunnelReport(
        run_id=None,
        strategy_id=declaration.strategy_id,
        preset_id=preset_id,
        start=start.isoformat(),
        end=end.isoformat(),
        fingerprint=fingerprint,
        status=Status.INCONCLUSIVE,
        checks=(gap,),
        first_difference=None,
        generated_at=None,
        data_hash=f"unavailable:{reason}",
        qualification_fingerprint=_qualification_identity(strategy_class, resolved),
    )


def _qualification_identity(strategy_class: type, config: dict[str, Any]) -> str:
    """Best-effort implementation identity for a gap report; empty when unknown."""
    try:
        from quantide.service.strategy_qualification import qualification_for

        return qualification_for(strategy_class, config=config).fingerprint
    except Exception:
        return ""


def _sample_check(
    strategy_class: type,
    name: str,
    preset_id: str | None,
    start: dt.date | None,
    end: dt.date | None,
) -> StrategyWindTunnelReport:
    from quantide.service.factor_presets import resolve_preset_selection
    from quantide.service.strategy_reports import record_report

    preset = resolve_preset_selection(preset_id) if preset_id else None
    config = config_for_run(name, strategy_class, preset)
    declaration = declaration_for_config(strategy_class, config)
    inputs, scope = _engine_inputs(
        strategy_class, config=config, start=start, end=end, preset_id=preset_id
    )
    report = evaluate_strategy(declaration=declaration, inputs=inputs, scope=scope)
    record_report(report)
    return report


def _verdict_for(
    strategy_class: type,
    preset_id: str | None,
    report: StrategyWindTunnelReport,
    start: dt.date | None,
    end: dt.date | None,
) -> Any:
    """Describe whether the deploy gate admits this implementation.

    Deployment is gated on the implementation's qualification, not on this
    exact-run replay result: a passing ``strategy check`` records the structural
    identity a user strategy needs, while a release-qualified built-in needs no
    run at all.  A FAIL report still records the implementation identity so the
    gate can reject it.
    """
    from quantide.service.strategy_gate import deploy_gate_verdict

    del start, end
    try:
        return deploy_gate_verdict(
            strategy_class,
            config=None,
            preset_id=preset_id,
            start=dt.date.fromisoformat(report.start),
            end=dt.date.fromisoformat(report.end),
        )
    except Exception as exc:  # the gate stays closed with the reason attached
        return _sample_verdict(
            report.strategy_id, preset_id, report, reason=f"无法核对仿真门禁：{exc}"
        )


def _sample_verdict(
    strategy_id: str,
    preset_id: str | None,
    report: StrategyWindTunnelReport,
    *,
    reason: str = "",
) -> Any:
    from quantide.service.strategy_gate import GateVerdict

    return GateVerdict(
        strategy_id=strategy_id,
        preset_id=preset_id,
        start=report.start,
        end=report.end,
        badge=Status.UNVERIFIED,
        reason=reason or "无法核对实现资格；请先运行 millionaire strategy qualify",
        fingerprint=report.qualification_fingerprint or report.fingerprint,
        data_hash=report.data_hash,
    )


def _engine_inputs(
    strategy_class: type,
    *,
    config: dict[str, Any],
    start: dt.date | None,
    end: dt.date | None,
    preset_id: str | None,
) -> tuple[TunnelInputs, TunnelScope]:
    """Real-engine inputs; an unusable environment is reported, never faked."""
    try:
        return real_engine_inputs(
            strategy_class, config=config, start=start, end=end, preset_id=preset_id
        )
    except Exception as exc:
        fallback = TunnelScope(
            start=start or dt.date(2024, 1, 2),
            end=end or dt.date(2024, 3, 29),
            preset_id=preset_id,
            data_hash=f"unavailable:{type(exc).__name__}: {exc}",
        )
        return TunnelInputs(), fallback


def list_strategies(args: Namespace) -> tuple[dict[str, Any], int]:
    """List every built-in strategy with its qualification and gate state."""
    from quantide.service.strategy_qualification import qualification_for

    classes = _load_classes()
    entries = []
    for name in sorted(classes):
        declaration = declaration_from_class(classes[name])
        report = unverified_report(declaration.strategy_id)
        badge = badge_for(report, current_fingerprint="")
        qualification = qualification_for(classes[name])
        entries.append(
            {
                "strategy_id": declaration.strategy_id,
                "display_name": declaration.display_name,
                "bar_interval": declaration.bar_interval,
                "badge": badge.value,
                "paper_eligible": may_enter_paper(badge),
                "qualification": qualification.status,
                "qualified": qualification.qualified,
                "qualification_source": qualification.source,
                "qualification_reason": qualification.reason,
            }
        )
    payload = envelope(
        "strategy.list", ok=True, status="OK", exit_code=0, data={"strategies": entries}
    )
    return payload, 0


def qualify_strategy(args: Namespace) -> tuple[dict[str, Any], int]:
    """Report one strategy implementation's qualification without running a replay.

    This is identity-only: it signs the strategy implementation and any external
    custom factor sources.  It never reads the local market and never replaces an
    execution (paper) gate verdict.
    """
    from quantide.service.strategy_qualification import qualification_for

    name = str(getattr(args, "strategy", None) or "").strip()
    if not name:
        raise ValueError("请提供策略名")
    classes = _load_classes()
    strategy_class = classes.get(name)
    if strategy_class is None:
        raise ValueError(f"找不到策略：{name}")
    preset_id = str(getattr(args, "preset", None) or "") or None
    config = None
    if preset_id:
        from quantide.service.factor_presets import resolve_preset_selection

        try:
            preset = resolve_preset_selection(preset_id)
            config = config_for_run(name, strategy_class, preset)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
    verdict = qualification_for(strategy_class, config=config)
    exit_code = STATUS_EXIT[Status.PASS if verdict.qualified else Status.UNVERIFIED]
    payload = envelope(
        "strategy.qualify",
        ok=verdict.qualified,
        status=verdict.status,
        exit_code=exit_code,
        fingerprints={"qualification_fingerprint": verdict.fingerprint},
        data=verdict.as_dict(),
    )
    return payload, exit_code


def _diagnostics(report: StrategyWindTunnelReport) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    for check in report.checks:
        if check.status is Status.FAIL:
            diagnostics.append(
                {
                    "code": "STRATEGY_CHECK_FAIL",
                    "message": f"{check.check_id}: {check.message}",
                    "first_difference": check.first_difference,
                }
            )
    if not diagnostics and report.status is not Status.PASS:
        diagnostics.append(
            {
                "code": "INSUFFICIENT_EVIDENCE",
                "message": "未提供回测执行器或数据不足，无法得出 PASS",
            }
        )
    return diagnostics


def _date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"非法日期: {value}") from exc
