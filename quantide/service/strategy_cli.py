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
    """Run S1–S5 for one strategy over a preset and date range."""
    classes = _load_classes()
    name = str(args.strategy)
    strategy_class = classes.get(name)
    if strategy_class is None:
        raise ValueError(f"找不到策略：{name}")
    declaration = declaration_from_class(strategy_class)
    start = _date(getattr(args, "start", None))
    end = _date(getattr(args, "end", None))
    inputs, scope = _engine_inputs(strategy_class, start=start, end=end)
    scope = TunnelScope(
        start=scope.start,
        end=scope.end,
        preset_id=getattr(args, "preset", None),
        data_hash=scope.data_hash,
        alignment_rules=scope.alignment_rules,
    )
    report = evaluate_strategy(declaration=declaration, inputs=inputs, scope=scope)
    payload = envelope(
        "strategy.check",
        ok=report.status is Status.PASS,
        status=report.status.value,
        exit_code=STATUS_EXIT[report.status],
        fingerprints={"strategy_fingerprint": report.fingerprint},
        data={
            "strategy_id": report.strategy_id,
            "run_id": report.run_id,
            "badge": badge_label(report.status),
            "start": report.start,
            "end": report.end,
            "checks": [check.as_dict() for check in report.checks],
            "first_difference": report.first_difference,
            "paper_eligible": may_enter_paper(report.status),
        },
        diagnostics=_diagnostics(report),
    )
    return payload, STATUS_EXIT[report.status]


def _engine_inputs(
    strategy_class: type, *, start: dt.date | None, end: dt.date | None
) -> tuple[TunnelInputs, TunnelScope]:
    """Real-engine inputs; an unusable environment is reported, never faked."""
    try:
        return real_engine_inputs(strategy_class, start=start, end=end)
    except Exception as exc:
        fallback = TunnelScope(
            start=start or dt.date(2024, 1, 2),
            end=end or dt.date(2024, 3, 29),
            data_hash=f"unavailable:{type(exc).__name__}: {exc}",
        )
        return TunnelInputs(), fallback


def list_strategies(args: Namespace) -> tuple[dict[str, Any], int]:
    """List every built-in strategy with its current badge and gate state."""
    classes = _load_classes()
    entries = []
    for name in sorted(classes):
        declaration = declaration_from_class(classes[name])
        report = unverified_report(declaration.strategy_id)
        badge = badge_for(report, current_fingerprint="")
        entries.append(
            {
                "strategy_id": declaration.strategy_id,
                "display_name": declaration.display_name,
                "bar_interval": declaration.bar_interval,
                "badge": badge.value,
                "paper_eligible": may_enter_paper(badge),
            }
        )
    payload = envelope(
        "strategy.list", ok=True, status="OK", exit_code=0, data={"strategies": entries}
    )
    return payload, 0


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
