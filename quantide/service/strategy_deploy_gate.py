"""Deploy/restart gate: implementation qualification + execution legality.

This is the corrected paper-deployment contract.  Deployment and restart are
gated on the implementation's qualification (structural identity) plus a legal
execution model and persisted integrity -- **not** on an exact-run local S1–S5
PASS.  Legal range, capital, fees, ordinary parameters and refreshed market data
therefore need no re-check; only editing the strategy source/version/required
datasets or an external custom factor invalidates the identity.

The module depends only on qualification and the gate's canonical config/verdict
primitives, avoiding a cycle with :mod:`quantide.service.strategy_gate`.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from quantide.data.datasets.wind_tunnel import Status

#: Qualification verdict label -> the five-state gate badge it implies.
_QUALIFICATION_BADGE: dict[str, Status] = {
    "RELEASE_QUALIFIED": Status.PASS,
    "QUALIFIED": Status.PASS,
    "FAIL": Status.FAIL,
    "STALE": Status.STALE,
    "UNRESOLVED": Status.UNVERIFIED,
    "UNVERIFIED": Status.UNVERIFIED,
}


def qualification_badge(status: str) -> Status:
    """Map a qualification verdict label to the deploy-gate badge state."""
    return _QUALIFICATION_BADGE.get(status, Status.UNVERIFIED)


def deploy_verdict(
    *,
    strategy_id: str,
    preset_id: str | None,
    start: dt.date,
    end: dt.date,
    qualification: Any,
    execution_gap: str | None,
) -> Any:
    """Compose the deploy verdict from qualification plus the execution gap.

    ``qualification`` is a :class:`~quantide.service.strategy_qualification
    .QualificationVerdict`; ``execution_gap`` is ``None`` when the paper execution
    model aligns.  The returned ``GateVerdict`` carries the structural identity as
    its fingerprint so a restart can re-verify integrity.
    """
    from quantide.service.strategy_gate import _gate_verdict

    fingerprint = str(getattr(qualification, "fingerprint", "") or "")
    if not getattr(qualification, "qualified", False):
        badge = qualification_badge(str(getattr(qualification, "status", "")))
        reason = str(getattr(qualification, "reason", "") or "")
    elif execution_gap is not None:
        badge, reason = Status.INCONCLUSIVE, execution_gap
    else:
        badge, reason = Status.PASS, ""
    return _gate_verdict(
        strategy_id, preset_id, start, end, badge=badge, reason=reason, fingerprint=fingerprint
    )


def require_backtest_paper_deploy(
    strategy_cls: Any, run: Any, config: dict[str, Any] | None
) -> Any:
    """Gate a finished backtest's paper deploy on qualification + legality.

    Shared by the analysis entry and the runtime deploy path; it needs a
    resolvable strategy, a finished run, the implementation qualification and a
    legal execution model -- never an exact-run local S1–S5 report.
    """
    from quantide.service.strategy_gate import (
        _strategy_id,
        canonical_backtest_config,
        paper_execution_gap,
    )
    from quantide.service.strategy_qualification import qualification_for
    from quantide.service.strategy_wind_tunnel import (
        SimulationGateError,
        require_paper_eligible,
    )

    if str(getattr(run, "status", "") or "") != "finished":
        raise SimulationGateError(
            f"这次回测还没有完成（当前状态：{run.status}），只有完成的回测才能转入仿真。"
        )
    effective = config if config is not None else run.config
    canonical = canonical_backtest_config(strategy_cls, effective, initial_cash=run.initial_cash)
    verdict = deploy_verdict(
        strategy_id=_strategy_id(strategy_cls),
        preset_id=getattr(run, "preset_id", None) or None,
        start=dt.date.fromisoformat(str(run.start_date)),
        end=dt.date.fromisoformat(str(run.end_date)),
        qualification=qualification_for(strategy_cls, config=canonical),
        execution_gap=paper_execution_gap(strategy_cls, canonical),
    )
    require_paper_eligible(verdict.strategy_id, verdict.badge, hint=verdict.reason)
    return verdict


__all__ = [
    "deploy_verdict",
    "qualification_badge",
    "require_backtest_paper_deploy",
]
