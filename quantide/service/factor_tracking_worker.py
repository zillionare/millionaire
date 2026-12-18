"""Durable run worker wiring for factor tracking."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from quantide.factors.registry import all_factor_ids
from quantide.service import factor_tracking as ft
from quantide.service.factor_runs import (
    CANCELLED,
    SUCCEEDED,
    FactorRun,
    FactorRunStore,
    FactorRunWorker,
    RunBudget,
    RunFence,
)
from quantide.service.process_runner import (
    CANCELLED as PROCESS_CANCELLED,
)
from quantide.service.process_runner import (
    FAILED as PROCESS_FAILED,
)
from quantide.service.process_runner import (
    TIMEOUT as PROCESS_TIMEOUT,
)
from quantide.service.process_runner import run_isolated
from quantide.service.worker_slot import WorkerSlot

# A daily tracking batch can cover the full market at multiple holding periods.
# Keep the shorter shared default for interactive studies and other jobs.
BUDGET = RunBudget(max_seconds=3600.0)
_LOCK = threading.RLock()
_STORE: FactorRunStore | None = None


def run_store() -> FactorRunStore:
    global _STORE
    root = ft._root()
    with _LOCK:
        if _STORE is None or _STORE.path != root / "runs.sqlite":
            _STORE = FactorRunStore(root / "runs.sqlite")
        return _STORE


def _isolated_status(state: dict[str, Any]) -> str:
    return ft._attempt_status(state.get("last_attempt")) or "failed"


def _tracking_target(run: FactorRun) -> dict[str, Any]:
    """Run the long numeric refresh in a child process, not the web process."""
    from quantide.config.settings import get_data_home
    from quantide.data import init_data

    init_data(get_data_home(), init_db=False)
    factor_ids = list(run.factor_ids)
    fence = RunFence(run_store(), run.run_id, run.owner)
    # A retry after a budget cancellation re-claims the same run; it must
    # resume the batch (missing/stale factors only) rather than restart it.
    force = bool(run.payload.get("force", True)) and run.attempt <= 1
    if run.scope == "factor" and len(factor_ids) == 1 and force:
        state = ft.refresh_factor(factor_ids[0], fence=fence)
        status = _isolated_status(state)
    else:
        # Automatic runs (and automatic single-factor follow-ups) share the
        # current-input skip so a resumed batch never redoes finished factors.
        refreshed = ft._refresh_group(factor_ids, run.lookback, fence=fence, force=force)
        if run.scope == "factor" and len(factor_ids) == 1 and not refreshed:
            status = _isolated_status(ft._load_summary_state(factor_ids[0]))
        else:
            status = _group_status(factor_ids)
    return {"status": status, "pending": ft._take_pending(factor_ids)}


def _group_status(factor_ids: list[str]) -> str:
    statuses = [_isolated_status(ft._load_summary_state(factor_id)) for factor_id in factor_ids]
    if "cancelled" in statuses or "superseded" in statuses:
        return CANCELLED
    if "failed" in statuses:
        return "failed"
    if "insufficient" in statuses:
        return "insufficient"
    return SUCCEEDED


def _execute_run(
    run: FactorRun,
    cancel: threading.Event,
    checkpoint: Any,
) -> str:
    factor_ids = list(run.factor_ids)
    with ft._REFRESH_LOCK:
        ft._REFRESHING.update(factor_ids)
    try:
        if callable(checkpoint):
            checkpoint("start", {"factors": factor_ids, "lookback": run.lookback})
        outcome = run_isolated(_tracking_target, run, timeout=BUDGET.max_seconds, cancel=cancel)
        if outcome.status == PROCESS_TIMEOUT:
            raise TimeoutError(outcome.error or "factor tracking exceeded its time budget")
        if outcome.status == PROCESS_FAILED:
            raise RuntimeError(outcome.error or "factor tracking failed")
        if outcome.status == PROCESS_CANCELLED or cancel.is_set():
            return CANCELLED
        if not isinstance(outcome.value, dict):
            return "failed"
        pending = outcome.value.get("pending")
        if isinstance(pending, list):
            ft._release_pending([str(factor_id) for factor_id in pending])
        status = outcome.value.get("status")
        return status if status in {SUCCEEDED, "failed", "insufficient", CANCELLED} else "failed"
    finally:
        with ft._REFRESH_LOCK:
            ft._REFRESHING.difference_update(factor_ids)


_SLOT = WorkerSlot(
    lambda: ft._root() / "runs.sqlite",
    lambda: FactorRunWorker(run_store(), _execute_run, budget=BUDGET, scopes=("factor", "group")),
)


def ensure_worker() -> FactorRunWorker:
    return _SLOT.ensure()


def reopen_worker() -> None:
    """Re-arm the slot for a fresh app lifespan after a previous shutdown."""
    _SLOT.reopen()


def worker_slot_closed() -> bool:
    """Whether this worker's owner has begun shutdown."""
    return _SLOT.closed


def stop_worker() -> None:
    _SLOT.stop()


def shutdown_worker() -> None:
    """Terminal stop used when the owning service begins shutdown."""
    _SLOT.shutdown()


def enqueue(
    factor_ids: list[str],
    *,
    lookback: str | None = None,
    profile_revisions: dict[str, int] | None = None,
    force: bool = True,
) -> list[str]:
    if _SLOT.closed:
        # Shutdown is in progress: do not create a run store, touch profile
        # files or start a poller over a config root being torn down.
        return []
    profiles = {factor_id: ft.load_profile(factor_id) for factor_id in factor_ids}
    blocked = [
        factor_id
        for factor_id, profile in profiles.items()
        if not ft._fp.profile_can_track(profile, profile.lookback)
    ]
    if blocked:
        raise ValueError(f"因子 {blocked[0]} 的风洞体检为 FAIL，禁止启用跟踪。")
    if lookback is None:
        lookbacks = {profile.lookback for profile in profiles.values()}
        if len(lookbacks) != 1:
            raise ValueError("factor run requires one lookback")
        lookback = lookbacks.pop()
    runs = run_store().enqueue(
        factor_ids,
        lookback=lookback,
        profile_revisions={
            factor_id: (profile_revisions or {}).get(factor_id, profile.revision)
            for factor_id, profile in profiles.items()
        },
        source_revision=ft._manifest_revision(),
        source_versions=ft._source_versions(),
        budget=BUDGET,
        force=force,
    )
    if runs:
        ensure_worker()
    return runs


def trigger_refresh(factor_id: str, *, force: bool = True) -> bool:
    profile = ft.load_profile(factor_id)
    return bool(enqueue([factor_id], lookback=profile.lookback, force=force))


def cancel_refresh(factor_id: str) -> bool:
    return bool(run_store().cancel_factors([factor_id]))


def trigger_refresh_all(
    should_stop: Callable[[], bool] | None = None, *, force: bool = True
) -> int:
    groups: dict[str, list[str]] = {}
    for factor_id in all_factor_ids():
        profile = ft.load_profile(factor_id)
        if ft._fp.profile_can_track(profile, profile.lookback):
            groups.setdefault(profile.lookback, []).append(factor_id)
    count = 0
    for lookback, factor_ids in groups.items():
        if should_stop is not None and should_stop():
            break
        if enqueue(factor_ids, lookback=lookback, force=force):
            count += len(factor_ids)
    return count


def recover() -> int:
    if _SLOT.closed:
        # Called by the startup catch-up thread; it must not recreate the run
        # store after the owning service has begun shutting down.
        return 0
    return run_store().recover()


def list_runs(status: str | None = None, limit: int = 100) -> list[FactorRun]:
    return run_store().list_runs(status=status, limit=limit)


def runs_path() -> Path:
    return run_store().path
