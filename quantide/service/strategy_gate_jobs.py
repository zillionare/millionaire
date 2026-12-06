"""Single-flight background jobs for backtest simulation-gate re-checks."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, replace
from typing import Any

from quantide.service.background import run_blocking, start_background
from quantide.service.strategy_gate import (
    TunnelToolError,
    execution_spec_for,
    resolve_backtest_identity,
    run_backtest_check,
    strategy_params,
)

ACTIVE_JOB_STATUSES = frozenset({"queued", "running"})


@dataclass(frozen=True)
class GateCheckJob:
    """Observable status of one asynchronous backtest wind-tunnel re-check."""

    job_id: str
    scope_key: str
    portfolio_id: str
    status: str
    message: str
    result_status: str = ""
    error: str = ""
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "scope_key": self.scope_key,
            "portfolio_id": self.portfolio_id,
            "status": self.status,
            "message": self.message,
            "result_status": self.result_status,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


_lock = threading.RLock()
_jobs_by_scope: dict[str, GateCheckJob] = {}
_scope_by_portfolio: dict[str, str] = {}


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def scope_key_for_backtest(portfolio_id: str) -> str:
    """Compute the single-flight scope key from the persisted backtest record."""
    run, strategy_cls, effective = resolve_backtest_identity(portfolio_id)
    identity = {
        "strategy_id": str(getattr(strategy_cls, "STRATEGY_ID", "") or run.strategy_name),
        "preset_id": run.preset_id or None,
        "start": str(run.start_date),
        "end": str(run.end_date),
        "params": strategy_params(strategy_cls, effective),
        "execution": execution_spec_for(strategy_cls, effective, initial_cash=run.initial_cash),
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    sid = identity["strategy_id"]
    pid = identity["preset_id"] or "-"
    return f"{sid}|{pid}|{run.start_date}|{run.end_date}|{digest[:16]}"


def _update_job(scope_key: str, job_id: str, **changes: Any) -> None:
    with _lock:
        current = _jobs_by_scope.get(scope_key)
        if current is None or current.job_id != job_id:
            return
        _jobs_by_scope[scope_key] = replace(current, **changes)


def _run_job_sync(portfolio_id: str, scope_key: str, job_id: str) -> None:
    _update_job(
        scope_key,
        job_id,
        status="running",
        message="正在隔离进程中重放本地行情（S1–S5）…",
    )
    try:
        report = run_backtest_check(portfolio_id)
    except TunnelToolError as exc:
        _update_job(
            scope_key,
            job_id,
            status="failed",
            result_status="",
            error=str(exc),
            message=f"重检失败：{exc}",
            finished_at=_now_iso(),
        )
        return
    except Exception as exc:
        _update_job(
            scope_key,
            job_id,
            status="failed",
            result_status="",
            error=f"{type(exc).__name__}: {exc}",
            message=f"重检异常：{exc}",
            finished_at=_now_iso(),
        )
        return
    _update_job(
        scope_key,
        job_id,
        status="completed",
        result_status=report.status.value,
        error="",
        message=f"重检完成：{report.status.value}",
        finished_at=_now_iso(),
    )


def _schedule_worker(portfolio_id: str, scope_key: str, job_id: str) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        worker = threading.Thread(
            target=_run_job_sync,
            args=(portfolio_id, scope_key, job_id),
            daemon=True,
            name=f"gate-check-{job_id}",
        )
        worker.start()
        return
    start_background(run_blocking(_run_job_sync, portfolio_id, scope_key, job_id))


def start_backtest_gate_check(portfolio_id: str) -> tuple[GateCheckJob, bool]:
    """Queue a single-flight local wind-tunnel re-check for ``portfolio_id``."""
    scope_key = scope_key_for_backtest(portfolio_id)
    with _lock:
        _scope_by_portfolio[portfolio_id] = scope_key
        existing = _jobs_by_scope.get(scope_key)
        if existing is not None and existing.status in ACTIVE_JOB_STATUSES:
            return existing, False
        job = GateCheckJob(
            job_id=uuid.uuid4().hex[:12],
            scope_key=scope_key,
            portfolio_id=portfolio_id,
            status="queued",
            message="已开始本地行情风洞重检，正在排队…",
            started_at=_now_iso(),
        )
        _jobs_by_scope[scope_key] = job
    _schedule_worker(portfolio_id, scope_key, job.job_id)
    return job, True


def get_backtest_gate_job(portfolio_id: str) -> GateCheckJob | None:
    """Return the active or latest gate check job for ``portfolio_id`` or its scope."""
    with _lock:
        scope_key = _scope_by_portfolio.get(portfolio_id)
        if scope_key is None:
            try:
                scope_key = scope_key_for_backtest(portfolio_id)
                _scope_by_portfolio[portfolio_id] = scope_key
            except TunnelToolError:
                return None
        return _jobs_by_scope.get(scope_key)


def reset_gate_jobs() -> None:
    """Clear in-memory job tracking between isolated tests."""
    with _lock:
        _jobs_by_scope.clear()
        _scope_by_portfolio.clear()


__all__ = [
    "ACTIVE_JOB_STATUSES",
    "GateCheckJob",
    "get_backtest_gate_job",
    "reset_gate_jobs",
    "scope_key_for_backtest",
    "start_backtest_gate_check",
]
