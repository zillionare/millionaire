"""Durable strategy wind-tunnel reports and the badge they imply.

A verdict is only meaningful for the exact fingerprint it was produced from, so
every report is stored next to its fingerprint and the badge is recomputed
against the *current* fingerprint on read.  Editing the strategy source, its
params or the sample data therefore turns a stored ``PASS`` into ``STALE``
without anyone having to remember to invalidate it (``AC-5317``/``AC-5318``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from filelock import FileLock

from quantide.config.paths import ensure_app_config_dir
from quantide.core.atomic_files import read_json_dict, write_json
from quantide.service.strategy_wind_tunnel import (
    Status,
    StrategyWindTunnelReport,
    badge_for,
)

REPORT_SCHEMA_VERSION = "1.0"
REPORT_NAME = "strategy_reports.json"
#: Keep only this many recent fingerprints per strategy in ``by_fingerprint`` (R-07).
MAX_FINGERPRINTS_PER_STRATEGY = 32


def _store_path() -> Path:
    return ensure_app_config_dir() / "strategies" / REPORT_NAME


def _scope_key(strategy_id: str, preset_id: str | None, start: str, end: str) -> str:
    """One badge per (strategy, preset, range); they never substitute for each other."""
    return f"{strategy_id}|{preset_id or '-'}|{start}|{end}"


def _reports(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return the scope-keyed report map, typed for the callers below."""
    raw = _load(path)["reports"]
    return {str(key): dict(value) for key, value in raw.items() if isinstance(value, dict)}


def _load(path: Path | None = None) -> dict[str, Any]:
    payload = read_json_dict(path or _store_path())
    if payload.get("schema_version") != REPORT_SCHEMA_VERSION:
        return {"schema_version": REPORT_SCHEMA_VERSION, "reports": {}, "by_fingerprint": {}}
    reports = payload.get("reports")
    by_fingerprint = payload.get("by_fingerprint")
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "reports": reports if isinstance(reports, dict) else {},
        "by_fingerprint": by_fingerprint if isinstance(by_fingerprint, dict) else {},
    }


def _quarantine_corrupt(target: Path) -> None:
    """Move an unreadable store aside so a fresh write can proceed.

    ``write_json`` refuses to replace a file it cannot parse (it would destroy
    the last known-good copy).  A corrupt store has no good copy to preserve, so
    it is renamed rather than deleted, keeping it available for diagnosis.
    """
    if not target.exists():
        return
    try:
        json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        target.replace(target.with_suffix(target.suffix + ".corrupt"))


def record_report(report: StrategyWindTunnelReport, *, path: Path | None = None) -> dict[str, Any]:
    """Persist one verdict under both its scope key and exact fingerprint.

    R-07: the whole read-modify-write runs under one ``FileLock`` so two
    concurrent writers cannot each load the same base and drop the other's
    verdict.  ``by_fingerprint`` keeps only the newest
    ``MAX_FINGERPRINTS_PER_STRATEGY`` entries per strategy so it does not grow
    without bound.
    """
    target = path or _store_path()
    key = _scope_key(report.strategy_id, report.preset_id, report.start, report.end)
    entry = report.as_dict()
    # A distinct lock file wraps the read-modify-write; ``write_json`` takes its
    # own ``<path>.lock`` for the atomic publish, so using the same name here
    # would self-deadlock (filelock is not reentrant across instances).
    with FileLock(str(target) + ".rmw.lock", timeout=30):
        payload = _load(target)
        payload["reports"][key] = entry
        if report.fingerprint:
            payload["by_fingerprint"][report.fingerprint] = entry
            protected = _protected_fingerprints(target)
            payload["by_fingerprint"] = _trim_fingerprints(
                payload["by_fingerprint"], protected=protected
            )
        _quarantine_corrupt(target)
        write_json(target, payload)
    return entry


def _spec_fingerprints(spec: Any, out: set[str]) -> None:
    if not isinstance(spec, dict):
        return
    for key in ("gate_fingerprint", "pass_fingerprint", "fingerprint"):
        value = str(spec.get(key) or "").strip()
        if value:
            out.add(value)
    snapshot = spec.get("gate_snapshot")
    if isinstance(snapshot, dict):
        snap_fp = str(snapshot.get("fingerprint") or "").strip()
        if snap_fp:
            out.add(snap_fp)


def _extract_protected(specs: Any, out: set[str]) -> None:
    items = specs.values() if isinstance(specs, dict) else specs if isinstance(specs, list) else ()
    for spec in items:
        _spec_fingerprints(spec, out)


def _protected_fingerprints(target: Path) -> set[str]:
    """Collect fingerprints still pinned by persisted or live runtime specs (N-4)."""
    from quantide.config.paths import get_strategy_runtime_state_path

    protected: set[str] = set()
    state_paths = {
        get_strategy_runtime_state_path(),
        target.parent.parent / "strategy_runtimes.json",
    }
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        _extract_protected(getattr(strategy_runtime_manager, "_runtime_specs", None), protected)
        _extract_protected(getattr(strategy_runtime_manager, "_backtest_history", None), protected)
        state_file = getattr(strategy_runtime_manager, "_state_file", None)
        if callable(state_file):
            state_paths.add(Path(state_file()))
    except Exception:
        pass
    for state_path in state_paths:
        payload = read_json_dict(state_path)
        _extract_protected(payload.get("strategy_runtimes"), protected)
        _extract_protected(payload.get("runtime_specs"), protected)
        _extract_protected(payload.get("backtest_history"), protected)
    return protected


def _trim_fingerprints(
    by_fingerprint: dict[str, Any], *, protected: set[str] | None = None
) -> dict[str, Any]:
    """Keep protected fingerprints plus recent ``MAX_FINGERPRINTS_PER_STRATEGY`` (R-07, N-4)."""
    protected_set = protected or set()
    grouped: dict[str, list[tuple[str, str]]] = {}
    keep: set[str] = set()
    for fingerprint, item in by_fingerprint.items():
        if not isinstance(item, dict):
            continue
        if fingerprint in protected_set:
            keep.add(fingerprint)
            continue
        strategy = str(item.get("strategy_id") or "")
        generated = str(item.get("generated_at") or "")
        grouped.setdefault(strategy, []).append((generated, fingerprint))
    for entries in grouped.values():
        entries.sort(reverse=True)
        keep.update(fingerprint for _, fingerprint in entries[:MAX_FINGERPRINTS_PER_STRATEGY])
    return {
        fingerprint: item for fingerprint, item in by_fingerprint.items() if fingerprint in keep
    }


def load_report(
    strategy_id: str,
    *,
    preset_id: str | None = None,
    start: str = "",
    end: str = "",
    fingerprint: str | None = None,
    path: Path | None = None,
) -> dict[str, Any] | None:
    payload = _load(path)
    if fingerprint:
        exact = payload["by_fingerprint"].get(fingerprint)
        if isinstance(exact, dict) and str(exact.get("strategy_id") or "") == strategy_id:
            return dict(exact)
    entry = payload["reports"].get(_scope_key(strategy_id, preset_id, start, end))
    return dict(entry) if isinstance(entry, dict) else None


def latest_report(strategy_id: str, *, path: Path | None = None) -> dict[str, Any] | None:
    """Return the newest stored verdict for a strategy, whatever its scope."""
    scoped = [entry for key, entry in _reports(path).items() if key.split("|", 1)[0] == strategy_id]
    if not scoped:
        return None
    return max(scoped, key=lambda entry: str(entry.get("generated_at") or ""))


def report_from_dict(payload: dict[str, Any]) -> StrategyWindTunnelReport:
    """Rebuild one stored verdict as the immutable report the badge reads."""
    from quantide.service.strategy_wind_tunnel import StrategyCheck

    checks = tuple(
        StrategyCheck(
            check_id=str(item.get("check_id") or ""),
            required=bool(item.get("required")),
            status=Status(str(item.get("status") or Status.INCONCLUSIVE.value)),
            message=str(item.get("message") or ""),
            first_difference=item.get("first_difference"),
            details=dict(item.get("details") or {}),
        )
        for item in payload.get("checks") or []
        if isinstance(item, dict)
    )
    return StrategyWindTunnelReport(
        run_id=payload.get("run_id"),
        strategy_id=str(payload.get("strategy_id") or ""),
        preset_id=payload.get("preset_id"),
        start=str(payload.get("start") or ""),
        end=str(payload.get("end") or ""),
        fingerprint=str(payload.get("fingerprint") or ""),
        status=Status(str(payload.get("status") or Status.UNVERIFIED.value)),
        checks=checks,
        first_difference=payload.get("first_difference"),
        generated_at=payload.get("generated_at"),
        data_hash=str(payload.get("data_hash") or ""),
    )


def current_badge(
    strategy_id: str, *, current_fingerprint: str, path: Path | None = None
) -> Status:
    """Recompute the badge for a strategy against its live fingerprint."""
    stored = latest_report(strategy_id, path=path)
    if stored is None:
        return Status.UNVERIFIED
    return badge_for(report_from_dict(stored), current_fingerprint=current_fingerprint)


__all__ = [
    "REPORT_NAME",
    "REPORT_SCHEMA_VERSION",
    "current_badge",
    "latest_report",
    "load_report",
    "record_report",
    "report_from_dict",
]
