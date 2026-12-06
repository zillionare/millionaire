"""Durable stock-selection signals for actual and shadow strategy instances.

A signal is the ranked selection a strategy computed for one closed slot.  It is
recorded at computation time - never reconstructed from fills and never re-run
by a page - so the actual account and its dry-run shadow can be compared on the
same trading day / closed slot while staying strictly independent:

* ``source="actual"`` and ``source="shadow"`` are separate keys;
* a slot that is still waiting for data or failed may be upgraded by a later
  successful retry, but a completed slot (ready / empty / unsupported) is never
  overwritten;
* nothing is backfilled for slots that never ran, so history stays truthful.

The store is deliberately lazy: importing this module must not create the
application database.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from loguru import logger

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_db_path
from quantide.service.sqlite_support import open_connection
from quantide.service.strategy_signal_types import (
    AWAITING_DATA,
    EMPTY,
    FAILED,
    READY,
    RETRYABLE_STATUSES,
    TERMINAL_STATUSES,
    UNSUPPORTED,
    UNSUPPORTED_REASON,
    UPGRADE_GUARD_SQL,
    SignalWrite,
    StrategySignal,
    signal_key,
)

ACTUAL = "actual"
SHADOW = "shadow"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_signals (
    signal_key TEXT PRIMARY KEY,
    runtime_id TEXT NOT NULL,
    portfolio_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    bar_interval TEXT NOT NULL DEFAULT '1d',
    slot TEXT NOT NULL,
    signal_date TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    data_cutoff TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    engine TEXT NOT NULL DEFAULT '',
    model_ref TEXT NOT NULL DEFAULT '',
    candidates TEXT NOT NULL DEFAULT '[]',
    targets TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strategy_signals_lookup
    ON strategy_signals(runtime_id, source, slot);
CREATE INDEX IF NOT EXISTS idx_strategy_signals_portfolio
    ON strategy_signals(portfolio_id, slot);
"""

_UPSERT_SQL = (
    """
INSERT INTO strategy_signals
(signal_key, runtime_id, portfolio_id, strategy_id, source,
 bar_interval, slot, signal_date, generated_at, data_cutoff,
 status, engine, model_ref, candidates, targets, error, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(signal_key) DO UPDATE SET
    signal_date=excluded.signal_date,
    generated_at=excluded.generated_at,
    data_cutoff=excluded.data_cutoff,
    status=excluded.status,
    engine=excluded.engine,
    model_ref=excluded.model_ref,
    candidates=excluded.candidates,
    targets=excluded.targets,
    error=excluded.error
"""
    + UPGRADE_GUARD_SQL
)


def _row_to_signal(row: sqlite3.Row) -> StrategySignal:
    return StrategySignal(
        runtime_id=str(row["runtime_id"]),
        portfolio_id=str(row["portfolio_id"]),
        source=str(row["source"]),
        slot=str(row["slot"]),
        signal_date=str(row["signal_date"]),
        generated_at=str(row["generated_at"]),
        status=str(row["status"]),
        bar_interval=str(row["bar_interval"]),
        strategy_id=str(row["strategy_id"]),
        data_cutoff=str(row["data_cutoff"]),
        engine=str(row["engine"]),
        model_ref=str(row["model_ref"]),
        candidates=tuple(json.loads(row["candidates"] or "[]")),
        targets=tuple(json.loads(row["targets"] or "[]")),
        error=str(row["error"]),
    )


class StrategySignalStore:
    """SQLite store for per-slot actual and shadow selections."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = external_runtime_path(path) if path else get_app_db_path()
        self._lock = threading.RLock()
        self._schema_ready = False

    def rebind(self, path: str | Path) -> None:
        """Move the store after the app config override is applied.

        Rebinding only records the destination; the database is created on the
        first read/write, because importing a module that holds a store must not
        create the application database.
        """
        resolved = external_runtime_path(path)
        with self._lock:
            if resolved != self.path:
                self.path = resolved
                self._schema_ready = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open the database lazily, creating the schema on first use."""
        if not self._schema_ready:
            self.ensure_schema()
        with open_connection(self.path) as connection:
            yield connection

    def ensure_schema(self) -> None:
        with self._lock:
            if self._schema_ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open_connection(self.path) as connection:
                connection.executescript(_SCHEMA)
            self._schema_ready = True

    def record(self, write: SignalWrite | None = None, /, **fields: Any) -> bool:
        """Persist one slot's signal.

        Returns True when the row was inserted or upgraded.  A finished slot
        (``ready`` / ``empty`` / ``unsupported``) is never overwritten, so
        repeated ticks and restarts stay idempotent while a slot that was still
        waiting for data or failed can be replaced by a later successful retry.

        Either pass a :class:`SignalWrite` or its keyword fields; the dataclass
        keeps the typed schema while existing callers stay unchanged.
        """
        entry = write if write is not None else SignalWrite(**fields)
        with self._lock, self._connect() as connection:
            return connection.execute(_UPSERT_SQL, entry.to_params()).rowcount > 0

    def get(
        self,
        runtime_id: str,
        *,
        source: str,
        slot: str | None = None,
        bar_interval: str = "1d",
    ) -> StrategySignal | None:
        """Return the newest signal for ``slot`` (or the latest one)."""
        if not self.path.exists():
            # A rebound singleton can outlive a torn-down config dir; a missing
            # database means no record exists, not an error.
            return None
        with self._lock, self._connect() as connection:
            if slot is None:
                row = connection.execute(
                    "SELECT * FROM strategy_signals "
                    "WHERE runtime_id=? AND source=? AND bar_interval=? "
                    "ORDER BY slot DESC LIMIT 1",
                    (runtime_id, source, bar_interval),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM strategy_signals WHERE signal_key=?",
                    (signal_key(runtime_id, source, slot, bar_interval),),
                ).fetchone()
        return _row_to_signal(row) if row is not None else None

    def list_for_slot(
        self, runtime_id: str, *, slot: str, bar_interval: str = "1d"
    ) -> dict[str, StrategySignal]:
        """Return both instances' signals for one slot, keyed by ``source``."""
        if not self.path.exists():
            return {}
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM strategy_signals WHERE runtime_id=? AND slot=? AND bar_interval=?",
                (runtime_id, slot, bar_interval),
            ).fetchall()
        return {str(row["source"]): _row_to_signal(row) for row in rows}

    def for_portfolio_slot(
        self, portfolio_id: str, *, slot: str, bar_interval: str = "1d"
    ) -> dict[str, StrategySignal]:
        """Return both instances' signals for one account and slot."""
        if not self.path.exists():
            return {}
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM strategy_signals WHERE portfolio_id=? AND slot=? AND bar_interval=?",
                (portfolio_id, slot, bar_interval),
            ).fetchall()
        return {str(row["source"]): _row_to_signal(row) for row in rows}

    def latest_slot(
        self,
        portfolio_id: str,
        *,
        bar_interval: str = "1d",
        source: str | None = None,
        as_of: str | None = None,
    ) -> str | None:
        """Return the newest slot *any* instance of this account recorded.

        Anchoring on this instead of a per-instance success cursor means a slot
        that is only waiting for data or failed still shows up as the current
        one, rather than silently displaying an older successful slot.
        """
        if not self.path.exists():
            return None
        clauses = ["portfolio_id=?", "bar_interval=?"]
        params: list[Any] = [portfolio_id, bar_interval]
        if source is not None:
            clauses.append("source=?")
            params.append(source)
        if as_of is not None:
            # Same closed slot on both instances, never "their latest, whenever".
            clauses.append("slot<=?")
            params.append(as_of)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT MAX(slot) AS slot FROM strategy_signals WHERE " + " AND ".join(clauses),
                tuple(params),
            ).fetchone()
        value = str(row["slot"] or "") if row is not None else ""
        return value or None

    def recent(
        self, runtime_id: str, *, source: str, limit: int = 20, bar_interval: str = "1d"
    ) -> list[StrategySignal]:
        if not self.path.exists():
            return []
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM strategy_signals "
                "WHERE runtime_id=? AND source=? AND bar_interval=? "
                "ORDER BY slot DESC LIMIT ?",
                (runtime_id, source, bar_interval, max(1, int(limit))),
            ).fetchall()
        return [_row_to_signal(row) for row in rows]

    def latest_for_portfolio(
        self,
        portfolio_id: str,
        *,
        source: str,
        slot: str | None = None,
        bar_interval: str | None = None,
        as_of: str | None = None,
    ) -> StrategySignal | None:
        """Return the newest signal one account's instance wrote for itself."""
        if not self.path.exists():
            return None
        clauses = ["portfolio_id=?", "source=?"]
        params: list[Any] = [portfolio_id, source]
        if bar_interval is not None:
            clauses.append("bar_interval=?")
            params.append(bar_interval)
        if slot is not None:
            clauses.append("slot=?")
            params.append(slot)
        if as_of is not None:
            clauses.append("slot<=?")
            params.append(as_of)
        order = "generated_at DESC" if slot is not None else "slot DESC"
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM strategy_signals WHERE "
                + " AND ".join(clauses)
                + f" ORDER BY {order} LIMIT 1",
                tuple(params),
            ).fetchone()
        return _row_to_signal(row) if row is not None else None


_default_store: StrategySignalStore | None = None
_default_lock = threading.Lock()

_STORES: dict[str, StrategySignalStore] = {}
_STORES_LOCK = threading.Lock()
_STORES_MAX = 8


def default_store() -> StrategySignalStore:
    """Return the app-wide store, creating it on first use (not on import)."""
    global _default_store
    with _default_lock:
        if _default_store is None:
            _default_store = StrategySignalStore()
        return _default_store


def rebind_default(path: str | Path) -> StrategySignalStore:
    """Point the app-wide store at ``path`` for a new app config directory."""
    global _default_store
    with _default_lock:
        if _default_store is None:
            _default_store = StrategySignalStore(path)
        else:
            _default_store.rebind(path)
        return _default_store


def store_for(path: str | Path) -> StrategySignalStore:
    """Return a signal store bound to ``path`` (the runtime's tracking DB)."""
    resolved = external_runtime_path(path)
    key = str(resolved)
    with _STORES_LOCK:
        store = _STORES.get(key)
        if store is None or not store.path.exists():
            if len(_STORES) >= _STORES_MAX:
                # Long-lived processes normally use one path; tests and embedded
                # instances can accumulate per-session databases.
                _STORES.pop(next(iter(_STORES)))
            store = StrategySignalStore(resolved)
            _STORES[key] = store
        return store


class _DefaultStoreProxy:
    """Import-safe handle for the app-wide store.

    Modules keep a module-level ``signal_store`` name, but touching it must not
    create the application database.  Attribute access is forwarded to
    :func:`default_store` at call time, so importing a module that holds this
    handle is side-effect free.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(default_store(), name)

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"<lazy StrategySignalStore {default_store().path}>"


#: Module-level handle used by app wiring and web components; lazy on purpose.
signal_store: Any = _DefaultStoreProxy()


def preferred_slot(
    store: StrategySignalStore,
    portfolio_id: str,
    *,
    run: dict[str, Any] | None = None,
    bar_interval: str = "1d",
) -> str | None:
    """Return the newest slot either instance touched, or the run's last one.

    Records win over the run's *success* cursors, so a slot that is still
    waiting for data or failed is shown as current instead of an older
    successful one.  Both instances are then read at this same slot, so neither
    can present a different day as "now".
    """
    candidates: list[str] = []
    recorded = store.latest_slot(portfolio_id, bar_interval=bar_interval)
    if recorded:
        candidates.append(recorded)
    if run is not None:
        for key in ("last_tracking_slot", "last_tracking_date"):
            value = str(run.get(key) or "").strip()
            if value:
                candidates.append(value)
    return max(candidates) if candidates else None


def _normalise_targets(
    candidates: Sequence[dict[str, Any]], targets: Sequence[str] | None
) -> tuple[str, ...]:
    """Keep only targets that are also ranked candidates, in rank order."""
    candidate_assets = [str(item.get("asset") or "") for item in candidates]
    available = {asset for asset in candidate_assets if asset}
    if targets is None:
        return tuple(asset for asset in candidate_assets if asset)
    seen: set[str] = set()
    ordered: list[str] = []
    for asset in targets:
        value = str(asset or "")
        if value in available and value not in seen:
            seen.add(value)
            ordered.append(value)
    return tuple(ordered)


def _signal_from_decision(
    strategy: Any,
    *,
    runtime_id: str,
    portfolio_id: str,
    source: str,
    slot: str,
    signal_date: str | None,
    strategy_id: str,
    bar_interval: str,
) -> SignalWrite | None:
    """Translate the decision ``strategy`` published now, or ``None``."""
    decision = getattr(strategy, "_decision", None)
    if not isinstance(decision, dict):
        return None
    decided_for = str(decision.get("signal_date") or "")
    if not decided_for:
        # A decision always names the data date it was computed for.
        return None
    status = str(decision.get("status") or "")
    if status not in TERMINAL_STATUSES | RETRYABLE_STATUSES:
        return None
    candidates = tuple(decision.get("candidates") or ())
    return SignalWrite(
        runtime_id=runtime_id,
        portfolio_id=portfolio_id,
        source=source,
        slot=slot,
        signal_date=signal_date or decided_for,
        status=status,
        bar_interval=bar_interval,
        strategy_id=strategy_id,
        data_cutoff=str(decision.get("data_cutoff") or ""),
        engine=str(decision.get("engine") or ""),
        model_ref=str(decision.get("model_ref") or ""),
        candidates=candidates,
        targets=_normalise_targets(candidates, decision.get("targets")),
        error=str(decision.get("error") or decision.get("waiting_on") or ""),
    )


def record_decision(
    strategy: Any,
    *,
    runtime_id: str,
    portfolio_id: str,
    source: str,
    slot: str,
    signal_date: str | None = None,
    strategy_id: str = "",
    bar_interval: str = "1d",
    store: StrategySignalStore | None = None,
) -> bool:
    """Persist the decision ``strategy`` published for the *current* call.

    The strategy resets ``_decision`` at the start of every ``on_bar`` and only
    sets it when it actually attempted a decision, so a repeated tick, a tick
    outside the decision window, or a strategy that never ranks anything writes
    nothing.  The outcome of an earlier call is never reused: a slot that was
    waiting for data is upgraded by the later successful call that owns it.
    """
    write = _signal_from_decision(
        strategy,
        runtime_id=runtime_id,
        portfolio_id=portfolio_id,
        source=source,
        slot=slot,
        signal_date=signal_date,
        strategy_id=strategy_id,
        bar_interval=bar_interval,
    )
    if write is None:
        return False
    return (store or default_store()).record(write)


def safe_record_decision(strategy: Any, **kwargs: Any) -> bool:
    """Record a decision without ever disturbing the caller's trading flow.

    Signal bookkeeping is diagnostic: a database or serialisation error must
    not change matching, replay, or gap accounting.
    """
    try:
        return record_decision(strategy, **kwargs)
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break trading
        logger.warning("选股信号记录失败 {}: {}", kwargs.get("slot"), exc)
        return False


def safe_record(store: StrategySignalStore, **kwargs: Any) -> bool:
    """Write one explicit status without disturbing the caller's trading flow."""
    try:
        return store.record(**kwargs)
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break trading
        logger.warning("选股信号记录失败 {}: {}", kwargs.get("slot"), exc)
        return False


__all__ = [
    "ACTUAL",
    "AWAITING_DATA",
    "EMPTY",
    "FAILED",
    "READY",
    "RETRYABLE_STATUSES",
    "SHADOW",
    "TERMINAL_STATUSES",
    "SignalWrite",
    "StrategySignal",
    "StrategySignalStore",
    "UNSUPPORTED",
    "UNSUPPORTED_REASON",
    "default_store",
    "rebind_default",
    "record_decision",
    "safe_record",
    "safe_record_decision",
    "signal_key",
    "signal_store",
    "store_for",
]
