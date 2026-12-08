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
from loguru import logger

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
            protected, live_complete = _protected_fingerprints(target)
            # When the live manager could not be read, the protected set is
            # known to be incomplete.  Trimming then could delete a report that
            # a running strategy still points at, so keep every fingerprint and
            # let the next successful enumeration trim again.
            if live_complete:
                payload["by_fingerprint"] = _trim_fingerprints(
                    payload["by_fingerprint"], protected=protected
                )
        _quarantine_corrupt(target)
        write_json(target, payload)
    return entry


_PROTECTION_FIELDS = ("strategy_runtimes", "runtime_specs", "backtest_history")
_FINGERPRINT_KEYS = ("gate_fingerprint", "pass_fingerprint", "fingerprint")


def _add_fingerprint(value: Any, out: set[str]) -> bool:
    """Add one serialized fingerprint; ``False`` when its type is not a string."""
    if value is None or value == "":
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if text:
        out.add(text)
    return True


def _spec_fingerprints(spec: Any, out: set[str]) -> bool:
    """Collect one spec's fingerprints; ``False`` when its shape is unknown.

    The serialized contract is a mapping whose fingerprint fields are strings
    and whose ``gate_snapshot`` (when present) is a mapping with a string
    ``fingerprint``.  Anything else is a structural error: coercing it with
    ``str()`` would silently protect a value that is not the real fingerprint.
    """
    if not isinstance(spec, dict):
        return False
    complete = True
    for key in _FINGERPRINT_KEYS:
        complete = _add_fingerprint(spec.get(key), out) and complete
    snapshot = spec.get("gate_snapshot")
    if snapshot is None:
        return complete
    if not isinstance(snapshot, dict):
        return False
    return _add_fingerprint(snapshot.get("fingerprint"), out) and complete


def _extract_protected(specs: Any, out: set[str]) -> bool:
    """Collect fingerprints from a dict/list collection; ``False`` if untrusted.

    ``None`` is the legitimately absent section.  A mapping or a list is the
    documented shape; any other JSON value (string, number, bool) means the
    persisted protection set cannot be trusted.  Element shapes are checked too
    so a malformed entry is diagnosed instead of silently skipped.
    """
    if specs is None:
        return True
    if isinstance(specs, dict):
        items = list(specs.values())
    elif isinstance(specs, list):
        items = list(specs)
    else:
        return False
    complete = True
    for spec in items:
        if not _spec_fingerprints(spec, out):
            complete = False
    return complete


def _read_state_payload(state_path: Path) -> tuple[dict[str, Any], bool]:
    """Read one persisted runtime-state file, distinguishing empty from broken.

    A missing file is a legitimate empty state.  A file that exists but cannot
    be read or parsed is *not* the same as "nothing is deployed": the persisted
    fingerprints are simply unknown, so the caller must not treat an empty
    result as an empty protection set.  The raw content is never logged.
    """
    if not state_path.exists():
        return {}, True
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning(
            "运行时状态文件无法读取（{}: {}）：{}；本次保留全部已存指纹，跳过报告截断",
            type(exc).__name__,
            exc,
            state_path.name,
        )
        return {}, False
    if not isinstance(payload, dict):
        logger.warning(
            "运行时状态文件结构无效（顶层不是 JSON 对象）：{}；本次保留全部已存指纹，跳过报告截断",
            state_path.name,
        )
        return {}, False
    return payload, True


def _extract_live_specs(manager: Any, out: set[str]) -> bool:
    """Collect fingerprints from the live manager; ``False`` if its shape is off.

    ``_runtime_specs`` is a mapping of serialized spec records.  ``_backtest_history``
    holds live ``BacktestRun`` objects, which are not serialized records, so only
    mapping entries there are fingerprint-bearing.
    """
    complete = True
    runtime_specs = manager._runtime_specs
    if not isinstance(runtime_specs, dict):
        complete = False
    else:
        complete = _extract_protected(runtime_specs, out) and complete
    history = manager._backtest_history
    if not isinstance(history, dict):
        complete = False
    else:
        for run in history.values():
            if isinstance(run, dict):
                complete = _spec_fingerprints(run, out) and complete
    return complete


def _live_protection() -> tuple[set[str], bool, Path | None]:
    """Protection from the in-process runtime manager, plus its state file."""
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager
    except ImportError:
        # Optional component: no live manager exists, so nothing live is pinned.
        return set(), True, None
    except Exception as exc:
        logger.warning(
            "策略运行时模块加载失败（{}: {}）；本次保留全部已存指纹，跳过报告截断",
            type(exc).__name__,
            exc,
        )
        return set(), False, None
    protected: set[str] = set()
    try:
        complete = _extract_live_specs(strategy_runtime_manager, protected)
    except Exception as exc:
        logger.warning(
            "策略运行时指纹枚举失败（{}: {}）；本次保留全部已存指纹，跳过报告截断",
            type(exc).__name__,
            exc,
        )
        return protected, False, None
    if not complete:
        logger.warning("策略运行时规格结构无效；本次保留全部已存指纹，跳过报告截断")
    state_path, path_ok = _live_state_path(strategy_runtime_manager)
    return protected, complete and path_ok, state_path


def _live_state_path(manager: Any) -> tuple[Path | None, bool]:
    """Resolve the manager's persisted state file; ``False`` if it cannot be."""
    try:
        state_file = manager._state_file
        if not callable(state_file):
            return None, True
        resolved = state_file()
        return (Path(resolved) if resolved is not None else None), True
    except Exception as exc:
        logger.warning(
            "策略运行时状态文件路径无法解析（{}: {}）；本次保留全部已存指纹，跳过报告截断",
            type(exc).__name__,
            exc,
        )
        return None, False


def _state_protection(state_path: Path) -> tuple[set[str], bool]:
    """Protection from one persisted state file; ``False`` when untrusted."""
    payload, payload_ok = _read_state_payload(state_path)
    protected: set[str] = set()
    complete = payload_ok
    for field in _PROTECTION_FIELDS:
        if field not in payload:
            continue
        if not _extract_protected(payload[field], protected):
            complete = False
            logger.warning(
                "运行时状态字段结构无效（{} 中的 {}）：本次保留全部已存指纹，跳过报告截断",
                state_path.name,
                field,
            )
    return protected, complete


def _protected_fingerprints(target: Path) -> tuple[set[str], bool]:
    """Collect fingerprints still pinned by persisted or live runtime specs (N-4).

    The second value says whether *all* protection sources could be read.  A
    missing optional component (``ImportError``) is a normal headless setup:
    persisted specs are then the whole truth.  Any other failure is logged and
    reported as incomplete, because an unread source may still pin a
    fingerprint that this set does not name -- treating that as "nothing is
    protected" would delete a report that is still in use.
    """
    from quantide.config.paths import get_strategy_runtime_state_path

    protected, complete, live_state_path = _live_protection()
    state_paths = {
        get_strategy_runtime_state_path(),
        target.parent.parent / "strategy_runtimes.json",
    }
    if live_state_path is not None:
        state_paths.add(live_state_path)
    for state_path in state_paths:
        state_protected, state_ok = _state_protection(state_path)
        protected |= state_protected
        complete = complete and state_ok
    return protected, complete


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


def reports_for_strategy(strategy_id: str, *, path: Path | None = None) -> list[dict[str, Any]]:
    """Return every stored verdict for a strategy, including by-fingerprint ones.

    The scope map keeps only the newest verdict per (strategy, preset, range),
    so a later re-check of the same scope can hide an earlier verdict for a
    different implementation identity.  ``by_fingerprint`` retains each distinct
    run identity, so both are scanned and de-duplicated by their fingerprint.
    """
    payload = _load(path)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key, entry in payload["reports"].items():
        if key.split("|", 1)[0] != strategy_id or not isinstance(entry, dict):
            continue
        entries.append(dict(entry))
        run_fp = str(entry.get("fingerprint") or "")
        if run_fp:
            seen.add(run_fp)
    for run_fp, entry in payload["by_fingerprint"].items():
        if run_fp in seen or not isinstance(entry, dict):
            continue
        if str(entry.get("strategy_id") or "") != strategy_id:
            continue
        entries.append(dict(entry))
    return entries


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
        qualification_fingerprint=str(payload.get("qualification_fingerprint") or ""),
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
