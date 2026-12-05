"""Bounded, actual-run slot TreeSHAP collection for the strict ablation report.

The 30m strategy scores one frozen cross-section per closed slot.  The strict
ablation needs the explanations produced by *that* model on *that* input, not a
trade-date replay.  This module provides an internal, opt-in sink installed only
around a strict replay:

* the strategy calls :func:`capture_decision` at decision time with the model
  instance and the exact frozen slot frame it just scored;
* only the selected targets are captured (slot + asset explicit), so same-day
  slots stay independent and nothing is reconstructed from fills;
* the sink has an explicit record cap and reports coverage, so a long window is
  never silently reduced to "the last 32 slots".

The sink is process-local and context-scoped; it never writes models to disk and
never changes a strategy's scoring path.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from quantide.strategies.example._ml_intraday import (
    ExplanationUnavailable,
    MinuteRankModel,
    explain_slot,
)

#: Hard cap for one run's captured explanations.  A larger window is reported as
#: truncated with its actual coverage instead of pretending the cap is all data.
DEFAULT_RECORD_LIMIT = 2048
#: Stable status/reason codes surfaced by the report.
AVAILABLE = "available"
PARTIAL = "partial"
UNAVAILABLE = "unavailable"


@dataclass
class _Sink:
    record_limit: int
    records: list[dict[str, Any]] = field(default_factory=list)
    attempts: int = 0
    dropped: int = 0
    skipped: int = 0
    failures: list[dict[str, str]] = field(default_factory=list)
    attempted_slots: set[str] = field(default_factory=set)
    captured_slots: set[str] = field(default_factory=set)
    skipped_slots: set[str] = field(default_factory=set)
    seen: set[tuple[str, str]] = field(default_factory=set)
    #: ``(slot, asset)`` keys already omitted because of the cap.  Only the key
    #: is retained, never the explanation payload, so a repeated over-budget
    #: request is counted once without holding extra contribution data.
    skipped_keys: set[tuple[str, str]] = field(default_factory=set)

    @property
    def budget_exhausted(self) -> bool:
        return len(self.records) >= self.record_limit

    def reserve(self, slot: str, asset: str) -> bool:
        """Claim one explanation request before the expensive TreeSHAP call.

        A repeated ``(slot, asset)`` is free (no attempt, no skip).  Once the
        record budget is full, later requests are counted as skipped *before*
        calling the explainer, so a full budget never triggers another
        (possibly failing) TreeSHAP computation.  Repeats of an already
        skipped key are counted once, keyed by ``(slot, asset)``; a different
        asset in the same slot or the same asset in another slot is distinct.
        """
        key = (slot, asset)
        if key in self.seen or key in self.skipped_keys:
            return False
        if self.budget_exhausted:
            self.skipped_keys.add(key)
            self.skipped += 1
            self.skipped_slots.add(slot)
            return False
        self.seen.add(key)
        self.attempted_slots.add(slot)
        self.attempts += 1
        return True

    def add(self, payload: dict[str, Any]) -> None:
        key = (str(payload.get("slot") or ""), str(payload.get("asset") or ""))
        if key not in self.seen:
            if self.budget_exhausted:
                self.dropped += 1
                return
            self.seen.add(key)
            self.attempted_slots.add(key[0])
        self.captured_slots.add(key[0])
        self.records.append(payload)

    def fail(self, slot: str, asset: str, reason: str) -> None:
        self.failures.append({"slot": slot, "asset": asset, "reason": reason})

    def _coverage(self) -> dict[str, Any]:
        coverage: dict[str, Any] = {
            "record_limit": self.record_limit,
            "attempted_records": self.attempts,
            "captured_records": len(self.records),
            "dropped_records": self.dropped,
            "skipped_records": self.skipped,
            "failed_records": len(self.failures),
            "attempted_slots": len(self.attempted_slots),
            "captured_slots": len(self.captured_slots),
            "skipped_slots": len(self.skipped_slots),
            # Truncation is the explicit record cap (dropped or skipped); a
            # failed explanation is a missing actual-run result and is never
            # smoothed over.
            "truncated": bool(self.dropped or self.skipped),
        }
        if self.captured_slots:
            ordered = sorted(self.captured_slots)
            coverage["first_slot"] = ordered[0]
            coverage["last_slot"] = ordered[-1]
        if self.skipped_slots:
            ordered = sorted(self.skipped_slots)
            coverage["skipped_first_slot"] = ordered[0]
            coverage["skipped_last_slot"] = ordered[-1]
        if self.failures:
            coverage["failure_reasons"] = sorted(
                {item["reason"] for item in self.failures if item.get("reason")}
            )
        return coverage

    def _digests(self) -> list[str]:
        return sorted(
            {
                str((record.get("model") or {}).get("model_digest") or "")
                for record in self.records
                if (record.get("model") or {}).get("model_digest")
            }
        )

    def _block(
        self,
        *,
        status: str,
        reason: str,
        coverage: dict[str, Any],
        records: list[dict[str, Any]],
        bindings: list[Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "reason": reason,
            "kind": "treeshap",
            "model_origin": "run_model",
            "model_ref": "",
            "coverage": coverage,
            "feature_bindings": bindings or [],
            "model_digests": self._digests(),
            "records": records,
        }

    def payload(self) -> dict[str, Any]:
        coverage = self._coverage()
        if not self.records:
            reason = self.failures[0]["reason"] if self.failures else "no_decisions"
            return self._block(status=UNAVAILABLE, reason=reason, coverage=coverage, records=[])
        bindings = (self.records[0].get("model") or {}).get("feature_bindings") or []
        signatures = {_binding_signature(record) for record in self.records}
        if len(signatures) > 1:
            # A run may retrain, but its declared feature binding must not
            # change mid-run: that would mix unrelated models in one block.
            return self._block(
                status=UNAVAILABLE,
                reason="同一次运行内模型特征绑定发生变化，不能作为同一模型解释",
                coverage=coverage,
                records=[],
            )
        if self.failures:
            reasons = coverage.get("failure_reasons") or ["unknown"]
            reason = (
                f"{len(self.failures)} 个槽位解释缺失（"
                + ", ".join(reasons)
                + "），不能冒充完整真实解释"
            )
            return self._block(status=UNAVAILABLE, reason=reason, coverage=coverage, records=[])
        if self.dropped or self.skipped:
            return self._block(
                status=PARTIAL,
                reason="捕获记录达到显式上限，已报告实际覆盖范围",
                coverage=coverage,
                records=self.records,
                bindings=bindings,
            )
        return self._block(
            status=AVAILABLE,
            reason="",
            coverage=coverage,
            records=self.records,
            bindings=bindings,
        )


def _binding_signature(record: Mapping[str, Any]) -> tuple[tuple[str, str, str, str], ...]:
    """Stable identity of one record's feature binding for the run consistency check."""
    return tuple(
        sorted(
            (
                str(item.get("factor_id") or ""),
                str(item.get("source_interval") or ""),
                str(item.get("input_column") or ""),
                str(item.get("model_column") or ""),
            )
            for item in ((record.get("model") or {}).get("feature_bindings") or [])
        )
    )


_ACTIVE: contextvars.ContextVar[_Sink | None] = contextvars.ContextVar(
    "decision_attribution_sink", default=None
)


@contextlib.contextmanager
def collect_decision_attribution(*, record_limit: int = DEFAULT_RECORD_LIMIT) -> Iterator[_Sink]:
    """Install a bounded sink for the duration of one real backtest run."""
    sink = _Sink(record_limit=max(1, int(record_limit)))
    token = _ACTIVE.set(sink)
    try:
        yield sink
    finally:
        _ACTIVE.reset(token)


def capture_decision(
    model: MinuteRankModel,
    cross_section: Any,
    slot: Any,
    assets: Sequence[str],
) -> None:
    """Capture actual-model TreeSHAP for the selected targets of one slot.

    No-op when no sink is installed, so a normal backtest pays only one
    context lookup per decision.  Each request reserves budget *before* the
    expensive explanation; once the explicit record cap is reached the rest are
    counted as skipped instead of being explained and failing.
    """
    sink = _ACTIVE.get()
    if sink is None:
        return
    unique = list(dict.fromkeys(str(value) for value in assets))
    if not unique:
        # A slot with no selected target has nothing to explain; it is not a
        # missing result and must not distort the coverage counters.
        return
    slot_key = slot.isoformat() if hasattr(slot, "isoformat") else str(slot)
    for asset in unique:
        if not sink.reserve(slot_key, asset):
            continue
        try:
            payload = explain_slot(model, cross_section, asset, slot=slot)
        except ExplanationUnavailable as exc:
            sink.fail(str(slot_key), asset, exc.reason)
        except Exception as exc:  # noqa: BLE001 - report, never break the run
            sink.fail(str(slot_key), asset, type(exc).__name__)
        else:
            sink.add(payload)


__all__ = [
    "AVAILABLE",
    "DEFAULT_RECORD_LIMIT",
    "PARTIAL",
    "UNAVAILABLE",
    "capture_decision",
    "collect_decision_attribution",
]
