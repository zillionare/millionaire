"""Implementation qualification: what S1–S5 verdict is *about*.

A run verdict answers "did this exact identity pass on this exact market?".
Qualification answers the narrower, durable question "is this strategy
implementation (and the external factor sources it uses) trusted?".

It signs only:

* the strategy implementation identity — ``STRATEGY_ID``, ``VERSION``, bar
  interval, required datasets, framework version and (for user code) the whole
  user strategy source hash R-01 already computes;
* the identity/source hash of every *external custom factor* the strategy uses.

It deliberately does **not** sign ordinary run evidence: parameters, dates,
capital, commission/slippage, preset names or the refreshed market data hash.
Those belong to the execution gate, which keeps its own stricter identity.

Trust rules (fail closed):

* a shipped built-in strategy that uses only built-in factors is release/CI
  qualified by construction and needs no local run;
* a user strategy, or a built-in that adds any external custom factor, must hold
  a current ``PASS`` report for its qualification fingerprint;
* an origin that cannot be proven, or a custom factor that cannot be resolved,
  is ``UNRESOLVED`` — never a pass, and never trusted by name.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from quantide.data.datasets.wind_tunnel import Status
from quantide.service.strategy_origin import StrategyOrigin, classify_origin
from quantide.service.strategy_wind_tunnel import (
    SimulationGateError,
    StrategyDeclaration,
    declaration_from_class,
)

#: Stable verdict labels used by the CLI, web badge and docs.
RELEASE_QUALIFIED = "RELEASE_QUALIFIED"
QUALIFIED = "QUALIFIED"
UNVERIFIED = "UNVERIFIED"
FAIL = "FAIL"
STALE = "STALE"
UNRESOLVED = "UNRESOLVED"

QUALIFICATION_CHECKER_VERSION = "1.0.0"
#: States that admit an implementation; anything else fails closed.
QUALIFIED_STATES: frozenset[str] = frozenset({RELEASE_QUALIFIED, QUALIFIED})


@dataclass(frozen=True)
class QualificationVerdict:
    """One implementation's qualification, with the identity it was judged on."""

    strategy_id: str
    status: str
    qualified: bool
    source: str
    fingerprint: str
    reason: str = ""
    origin: str = "user"
    external_factors: tuple[str, ...] = ()

    @property
    def actionable(self) -> bool:
        return self.status in {UNVERIFIED, STALE, FAIL}

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "status": self.status,
            "qualified": self.qualified,
            "source": self.source,
            "fingerprint": self.fingerprint,
            "reason": self.reason,
            "origin": self.origin,
            "external_factors": list(self.external_factors),
        }


# ------------------------------------------------------------- factor identity


def selected_factor_ids(strategy_class: type, config: dict[str, Any] | None) -> tuple[str, ...]:
    """Return the exact factor IDs the strategy resolves to, like the replay does."""
    from quantide.service import strategy_gate as sg

    effective = sg.canonical_backtest_config(strategy_class, config)
    return sg.selected_features(strategy_class, effective)


def external_factor_identity(
    factor_ids: Iterable[str], *, internal_features: tuple[str, ...] = ()
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Split factor IDs into external identity hashes and unresolved (unknown) IDs.

    Built-in factors carry no external source hash (D-48).  A factor ID that is
    neither a known built-in nor a discovered external plugin cannot be proven
    either way, so it is reported as unresolved and the caller fails closed.
    """
    from quantide.factors.plugins import discover_factor_plugins, is_builtin_plugin

    # Only the complete, ordered internal plan bypasses plugin lookup. A subset
    # or a preset with similar names still requires normal factor verification.
    factor_ids = tuple(factor_ids)
    if internal_features and factor_ids == internal_features:
        return {}, ()
    discovery = discover_factor_plugins()
    hashes: dict[str, str] = {}
    unresolved: list[str] = []
    for factor_id in factor_ids:
        plugin = discovery.by_id(factor_id)
        if plugin is not None and not is_builtin_plugin(plugin):
            if not plugin.source_hash:
                unresolved.append(factor_id)
            else:
                hashes[factor_id] = plugin.source_hash
            continue
        if _is_known_builtin(factor_id):
            continue
        unresolved.append(factor_id)
    return hashes, tuple(sorted(unresolved))


def _is_known_builtin(factor_id: str) -> bool:
    from quantide.factors.alpha import FEATURE_COLS
    from quantide.factors.minute_factors import MINUTE_FACTOR_IDS

    return factor_id in FEATURE_COLS or factor_id in MINUTE_FACTOR_IDS


# ------------------------------------------------------------------ fingerprint


def qualification_fingerprint(
    declaration: StrategyDeclaration,
    *,
    external_factors: dict[str, str],
) -> str:
    """Sign implementation identity plus external custom factor sources only."""
    payload = {
        "strategy_id": declaration.strategy_id,
        "version": declaration.version,
        "bar_interval": declaration.bar_interval,
        "required_datasets": list(declaration.required_datasets),
        "source_hash": declaration.source_hash,
        "external_factors": dict(sorted(external_factors.items())),
        "checker_version": QUALIFICATION_CHECKER_VERSION,
        "framework_version": _framework_version(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _framework_version() -> str:
    from quantide import __version__

    return f"framework:{__version__}"


# --------------------------------------------------------------------- verdicts


def _release_verdict(
    declaration: StrategyDeclaration, fingerprint: str, origin: StrategyOrigin
) -> QualificationVerdict:
    return QualificationVerdict(
        strategy_id=declaration.strategy_id,
        status=RELEASE_QUALIFIED,
        qualified=True,
        source="release",
        fingerprint=fingerprint,
        reason="",
        origin=origin.kind,
    )


def _unresolved_verdict(
    declaration: StrategyDeclaration,
    fingerprint: str,
    origin: StrategyOrigin,
    reason: str,
    unresolved: tuple[str, ...],
) -> QualificationVerdict:
    return QualificationVerdict(
        strategy_id=declaration.strategy_id,
        status=UNRESOLVED,
        qualified=False,
        source="none",
        fingerprint=fingerprint,
        reason=reason,
        origin=origin.kind,
        external_factors=unresolved,
    )


def _recorded_identity(report: dict[str, Any]) -> str:
    """Return the implementation identity a stored report was produced for."""
    return str(report.get("qualification_fingerprint") or report.get("fingerprint") or "")


def _report_verdict(
    declaration: StrategyDeclaration,
    fingerprint: str,
    origin: StrategyOrigin,
    report: dict[str, Any] | None,
    external: tuple[str, ...],
) -> QualificationVerdict:
    """Read a persisted S1–S5 verdict for this implementation fingerprint."""
    if report is None:
        return QualificationVerdict(
            strategy_id=declaration.strategy_id,
            status=UNVERIFIED,
            qualified=False,
            source="none",
            fingerprint=fingerprint,
            reason="策略验证尚未完成。请在策略列表点击「待验证」，自定义因子组合请从对应回测报告进入验证。",
            origin=origin.kind,
            external_factors=external,
        )
    status = str(report.get("status") or "")
    if _recorded_identity(report) != fingerprint:
        return QualificationVerdict(
            strategy_id=declaration.strategy_id,
            status=STALE,
            qualified=False,
            source="report",
            fingerprint=fingerprint,
            reason="策略或自定义因子的内容和上次验证时不一样了，请在策略列表重新做一次策略验证。",
            origin=origin.kind,
            external_factors=external,
        )
    if status == Status.PASS.value:
        return QualificationVerdict(
            strategy_id=declaration.strategy_id,
            status=QUALIFIED,
            qualified=True,
            source="report",
            fingerprint=fingerprint,
            reason="",
            origin=origin.kind,
            external_factors=external,
        )
    if status == Status.FAIL.value:
        return QualificationVerdict(
            strategy_id=declaration.strategy_id,
            status=FAIL,
            qualified=False,
            source="report",
            fingerprint=fingerprint,
            reason="策略验证未通过。请查看检查结果，修复后重新验证。",
            origin=origin.kind,
            external_factors=external,
        )
    return QualificationVerdict(
        strategy_id=declaration.strategy_id,
        status=UNVERIFIED,
        qualified=False,
        source="report",
        fingerprint=fingerprint,
        reason="上次策略验证未能确认策略通过，请查看检查结果后重试。",
        origin=origin.kind,
        external_factors=external,
    )


def default_qualification(strategy_class: type) -> QualificationVerdict:
    """Describe the shipped strategy, not an implicit selection of every local plugin.

    Only unconfigured built-in pickers expand an empty selection to the entire
    catalog. Never apply this display scope to saved runs or deployment checks.
    """
    if (
        classify_origin(strategy_class).builtin
        and getattr(strategy_class, "SUPPORTS_FEATURE_SELECTION", False)
        and getattr(strategy_class, "DEFAULT_FEATURES", None) is None
    ):
        from quantide.service.strategy_gate import canonical_config

        if not canonical_config(strategy_class, None).get("features"):
            shipped = [
                fid for fid in selected_factor_ids(strategy_class, None) if _is_known_builtin(fid)
            ]
            return qualification_for(strategy_class, config={"features": shipped})
    return qualification_for(strategy_class)


def qualification_for(
    strategy_class: type,
    *,
    config: dict[str, Any] | None = None,
) -> QualificationVerdict:
    """Return one strategy implementation's qualification; never reads the market."""
    declaration = declaration_from_class(strategy_class)
    origin = classify_origin(strategy_class)
    factor_ids = selected_factor_ids(strategy_class, config)
    external, unresolved = external_factor_identity(
        factor_ids, internal_features=declaration.internal_features
    )
    fingerprint = qualification_fingerprint(declaration, external_factors=external)
    if not declaration.source_resolved:
        return _unresolved_verdict(
            declaration,
            fingerprint,
            origin,
            "无法读取策略代码。请检查策略文件是否存在、可读，然后重新扫描。",
            unresolved,
        )
    if unresolved:
        return _unresolved_verdict(
            declaration,
            fingerprint,
            origin,
            f"无法识别因子：{', '.join(unresolved)}。请检查因子名称和文件，然后重新验证。",
            unresolved,
        )
    report = _latest_implementation_report(declaration, fingerprint)
    if origin.builtin and not external and not _recorded_fail(report, fingerprint):
        return _release_verdict(declaration, fingerprint, origin)
    return _report_verdict(declaration, fingerprint, origin, report, tuple(sorted(external)))


def _recorded_fail(report: dict[str, Any] | None, fingerprint: str) -> bool:
    """Whether a current report explicitly FAILed this implementation."""
    return (
        report is not None
        and _recorded_identity(report) == fingerprint
        and str(report.get("status") or "") == Status.FAIL.value
    )


def _latest_implementation_report(
    declaration: StrategyDeclaration, fingerprint: str
) -> dict[str, Any] | None:
    """Return the newest stored verdict for this strategy, or a matching one.

    A verdict recorded for exactly this implementation identity is preferred
    even when a newer verdict exists for a different identity (for example the
    same strategy re-checked on another range).  When none matches, the newest
    verdict is returned so the caller can report ``STALE`` rather than
    pretending nothing was ever checked.  A missing store stays ``None``.
    """
    from quantide.service.strategy_reports import latest_report, reports_for_strategy

    matches = [
        report
        for report in reports_for_strategy(declaration.strategy_id)
        if _recorded_identity(report) == fingerprint
    ]
    if matches:
        return max(matches, key=lambda entry: str(entry.get("generated_at") or ""))
    return latest_report(declaration.strategy_id)


def require_qualified(strategy_id: str, verdict: QualificationVerdict) -> None:
    """Raise unless the implementation is qualified; only qualified states pass."""
    if verdict.status in QUALIFIED_STATES and verdict.qualified:
        return
    raise SimulationGateError(
        f"策略「{strategy_id}」还没有通过策略验证，暂时不能进入仿真。{verdict.reason}"
    )


def qualification_label(status: str) -> str:
    return {
        RELEASE_QUALIFIED: "官方已验证",
        QUALIFIED: "本地已验证",
        UNVERIFIED: "待验证",
        FAIL: "验证未通过",
        STALE: "需重新验证",
        UNRESOLVED: "无法验证",
    }.get(status, "待验证")


__all__ = [
    "FAIL",
    "QUALIFIED",
    "QUALIFIED_STATES",
    "QUALIFICATION_CHECKER_VERSION",
    "QualificationVerdict",
    "RELEASE_QUALIFIED",
    "STALE",
    "UNRESOLVED",
    "UNVERIFIED",
    "default_qualification",
    "external_factor_identity",
    "qualification_fingerprint",
    "qualification_for",
    "qualification_label",
    "require_qualified",
    "selected_factor_ids",
]
