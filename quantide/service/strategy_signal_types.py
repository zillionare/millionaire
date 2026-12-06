"""Signal record type and status vocabulary shared by the signal store."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

#: A signal exists with a ranked selection.
READY = "ready"
#: The selection ran on complete data and legitimately produced no candidate.
EMPTY = "empty"
#: The slot is closed but its data (or model) was not available yet.
AWAITING_DATA = "awaiting_data"
#: The selection raised; ``error`` explains what failed.
FAILED = "failed"
#: This interval/strategy combination does not produce a stock selection.
UNSUPPORTED = "unsupported"
#: Explanation shown for a slot whose strategy never ranks stocks at that bar.
UNSUPPORTED_REASON = "该策略在 30 分钟周期不做选股，仅维护运行状态。"

#: Statuses that represent a finished computation.  They are never overwritten.
TERMINAL_STATUSES = frozenset({READY, EMPTY, UNSUPPORTED})
#: Statuses that a later retry may upgrade.
RETRYABLE_STATUSES = frozenset({AWAITING_DATA, FAILED})

#: ``INSERT ... ON CONFLICT`` guard: only an unfinished slot may be replaced.
UPGRADE_GUARD_SQL = "WHERE strategy_signals.status IN ('awaiting_data', 'failed')"


def signal_key(runtime_id: str, source: str, slot: str, bar_interval: str = "1d") -> str:
    """Return the idempotency key for one instance's closed slot."""
    return "|".join((runtime_id, source, bar_interval, slot))


@dataclass(frozen=True)
class SignalWrite:
    """One slot's signal as computed by a running instance."""

    runtime_id: str
    portfolio_id: str
    source: str
    slot: str
    signal_date: str
    status: str
    bar_interval: str = "1d"
    strategy_id: str = ""
    data_cutoff: str = ""
    engine: str = ""
    model_ref: str = ""
    candidates: tuple[dict[str, Any], ...] = ()
    targets: tuple[str, ...] = ()
    error: str = ""
    generated_at: str | None = None

    def to_params(self) -> tuple[Any, ...]:
        """Return the positional values for the store's upsert."""
        now = self.generated_at or dt.datetime.now().isoformat(timespec="seconds")
        return (
            signal_key(self.runtime_id, self.source, self.slot, self.bar_interval),
            self.runtime_id,
            self.portfolio_id,
            self.strategy_id,
            self.source,
            self.bar_interval,
            self.slot,
            self.signal_date,
            now,
            self.data_cutoff,
            self.status,
            self.engine,
            self.model_ref,
            json.dumps(list(self.candidates), ensure_ascii=False),
            json.dumps(list(self.targets), ensure_ascii=False),
            self.error,
            now,
        )


@dataclass(frozen=True)
class StrategySignal:
    """One persisted selection for a single slot."""

    runtime_id: str
    portfolio_id: str
    source: str
    slot: str
    signal_date: str
    generated_at: str
    status: str
    bar_interval: str = "1d"
    strategy_id: str = ""
    data_cutoff: str = ""
    engine: str = ""
    model_ref: str = ""
    candidates: tuple[dict[str, Any], ...] = ()
    targets: tuple[str, ...] = ()
    error: str = ""

    @property
    def terminal(self) -> bool:
        """Whether this record is a finished computation."""
        return self.status in TERMINAL_STATUSES

    def as_dict(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "portfolio_id": self.portfolio_id,
            "source": self.source,
            "slot": self.slot,
            "signal_date": self.signal_date,
            "generated_at": self.generated_at,
            "status": self.status,
            "bar_interval": self.bar_interval,
            "strategy_id": self.strategy_id,
            "data_cutoff": self.data_cutoff,
            "engine": self.engine,
            "model_ref": self.model_ref,
            "candidates": list(self.candidates),
            "targets": list(self.targets),
            "error": self.error,
        }


__all__ = [
    "AWAITING_DATA",
    "EMPTY",
    "FAILED",
    "READY",
    "RETRYABLE_STATUSES",
    "TERMINAL_STATUSES",
    "UNSUPPORTED",
    "UNSUPPORTED_REASON",
    "UPGRADE_GUARD_SQL",
    "SignalWrite",
    "StrategySignal",
    "signal_key",
]
