"""Transactional provider connection/switch: preflight, factor rebase, enable.

The AI Studio "接入" choice and the System Settings custom-source button call
this one service.  A switch is persisted before any write so a second click can
see the running/succeeded/failed state, and every failure after the first write
restores the previous registry bytes and factor values (no half-switched data).

Ordered steps (all recorded in the journal):

1. ``preflight`` — bounded preview in an isolated child; required datasets,
   required daily fields, ST warning, and the overlap-based factor plan;
2. ``factor_rebase`` — multiply old ``adjust`` values by each asset's
   overlap median so the old history is on the new provider's factor basis;
   only ``adjust`` changes;
3. ``enable`` — register ownership for every declared slice of the provider;
4. ``cancel_old_tasks`` — stop the currently running sync task only when it
   overlaps the switched datasets and belongs to an older source;
5. ``start_sync`` — create an append-only sync task carrying the provider id
   and launch it in the background;
6. ``verify`` — all declared keys must now be owned by the provider.
"""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir, normalize_data_home
from quantide.core.atomic_files import atomic_path, read_json_dict, write_json
from quantide.data.datasets.registry import (
    ProviderRegistryError,
    enable_key,
    enable_provider,
    load_registry,
    registry_path,
)
from quantide.data.datasets.schema import DatasetId
from quantide.data.datasets.store import (
    rebase_daily_adjust,
    restore_daily_backups,
)
from quantide.service.provider_preview import run_provider_preview

JOURNAL_NAME = "provider_switches.json"
ORIGIN_PREFIX = "provider_switch:"

#: Short-lived preview cache so the completion panel does not respawn a child
#: on every HTMX refresh while nothing changed.
_PREVIEW_TTL_SECONDS = 10.0
_PREVIEW_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SWITCH_LOCK = threading.RLock()
_CACHE_LOCK = threading.Lock()

_STAGE_DATASETS: dict[str, tuple[DatasetId, ...]] = {
    "calendar": ("calendar",),
    "stock_list": ("security_list",),
    "daily_bars": ("bars:1d",),
    "daily_basic": (),
    "index_bars": (),
    "index_weight": (),
    "minute_bars": ("bars:30m",),
}


class ProviderSwitchError(RuntimeError):
    """The requested provider switch cannot be started or completed."""


def journal_path() -> Path:
    return get_app_config_dir() / JOURNAL_NAME


def _load_journal() -> list[dict[str, Any]]:
    payload = read_json_dict(journal_path())
    switches = payload.get("switches")
    if not isinstance(switches, list):
        return []
    return [dict(item) for item in switches if isinstance(item, dict)]


def _save_journal(switches: list[dict[str, Any]]) -> None:
    write_json(
        journal_path(),
        {"schema_version": "1.0", "switches": switches[-100:]},
    )


def list_switches(provider_id: str | None = None, *, limit: int = 20) -> list[dict[str, Any]]:
    records = _load_journal()
    if provider_id:
        records = [item for item in records if item.get("provider_id") == provider_id]
    records.reverse()
    return records[: max(1, int(limit))]


def latest_switch(provider_id: str | None = None) -> dict[str, Any] | None:
    records = list_switches(provider_id, limit=1)
    return records[0] if records else None


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _persist_record(record: dict[str, Any]) -> None:
    switches = _load_journal()
    for index, item in enumerate(switches):
        if item.get("switch_id") == record.get("switch_id"):
            switches[index] = dict(record)
            break
    else:
        switches.append(dict(record))
    _save_journal(switches)


def _step(record: dict[str, Any], name: str, status: str, message: str = "", **extra: Any) -> None:
    entry = {"name": name, "status": status, "message": message, "at": _now(), **extra}
    steps = list(record.get("steps") or [])
    steps.append(entry)
    record["steps"] = steps
    record["updated_at"] = entry["at"]
    _persist_record(record)


def _preview_key(
    provider_id: str, directory: str | Path | None, data_home: str | Path | None
) -> str:
    record = load_registry().providers.get(provider_id)
    fingerprint = record.fingerprint if record is not None else ""
    directory_key = Path(str(directory or "")).absolute()
    home_key = Path(normalize_data_home(data_home))
    return f"{provider_id}:{fingerprint}:{directory_key}:{home_key}"


def preview_provider(
    provider_id: str,
    *,
    directory: str | Path | None = None,
    data_home: str | Path | None = None,
    timeout: float | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run the isolated coverage/factor preview and return plain JSON.

    Cached briefly by provider fingerprint + directories so repeated panel
    renders stay fast; a changed provider source changes the fingerprint.
    """
    key = _preview_key(provider_id, directory, data_home)
    now = time.monotonic()
    if use_cache:
        with _CACHE_LOCK:
            cached = _PREVIEW_CACHE.get(key)
            if cached is not None and (now - cached[0]) <= _PREVIEW_TTL_SECONDS:
                return dict(cached[1])
    outcome = run_provider_preview(
        provider_id,
        directory=directory,
        data_home=normalize_data_home(data_home),
        timeout=150.0 if timeout is None else timeout,
    )
    if not outcome.ok:
        result = {
            "status": "error",
            "code": outcome.status,
            "message": outcome.error or "预检子进程未返回结果；请重试",
        }
    else:
        result = dict(outcome.value or {})
    with _CACHE_LOCK:
        _PREVIEW_CACHE[key] = (time.monotonic(), dict(result))
    return result


def clear_preview_cache() -> None:
    with _CACHE_LOCK:
        _PREVIEW_CACHE.clear()


def _target_keys(capabilities: tuple[Any, ...]) -> list[str]:
    keys: list[str] = []
    for capability in capabilities:
        interval = capability.interval
        for market in sorted(capability.normalized_markets()):
            keys.append(enable_key(capability.dataset, market, interval))
    return list(dict.fromkeys(keys))


def _coverage_blocker(result: dict[str, Any]) -> str:
    from quantide.data.datasets.provider_coverage import blocking_text

    if result.get("status") != "ok":
        return str(result.get("message") or "Provider 预检失败")
    coverage = result.get("coverage")
    if not isinstance(coverage, dict):
        return "Provider 预检未返回覆盖结论"
    if coverage.get("approved") is not True:
        return blocking_text(coverage) or "必需数据覆盖不完整，不能接入"
    factor = result.get("factor")
    if not isinstance(factor, dict):
        return "Provider 预检未返回复权换算结论"
    if factor.get("ok") is not True:
        return str(factor.get("error") or "重叠复权因子换算预检失败，拒绝切换")
    return ""


def _registry_snapshot() -> tuple[Path, bytes | None]:
    path = registry_path()
    return path, path.read_bytes() if path.exists() else None


def _restore_registry(path: Path, snapshot: bytes | None) -> None:
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_path(path) as temporary:
        temporary.write_bytes(snapshot)


def _cancel_overlapping_tasks(provider_id: str, switched: set[str]) -> dict[str, Any]:
    """Cancel only a running sync task that overlaps the switched datasets."""
    from quantide.service.data_sync import SyncParams, data_sync_service

    task_id = data_sync_service.running_task_id
    if task_id is None:
        return {"cancelled": None, "message": "没有正在运行的同步任务"}
    task = data_sync_service.get_task(task_id)
    if task is None:
        return {"cancelled": None, "message": "运行中的任务记录不存在"}
    params = SyncParams.from_dict(task.to_params())
    if params.provider_id == provider_id:
        return {"cancelled": None, "message": "运行中的任务属于本次 Provider，保留"}
    task_datasets: set[str] = set()
    for stage in params.selected_stages():
        task_datasets.update(_STAGE_DATASETS.get(stage, ()))
    if not (task_datasets & switched):
        return {
            "cancelled": None,
            "message": f"运行中的任务 {task_id} 不涉及被切换的数据集，保留",
        }
    if not data_sync_service.cancel(task_id):
        return {"cancelled": None, "message": f"运行中的任务 {task_id} 未取消"}
    return {"cancelled": task_id, "message": f"已取消旧的同步任务 {task_id}"}


def _append_start(
    preview: dict[str, Any], start: str | dt.date | None, end: str | dt.date | None
) -> tuple[dt.date, dt.date]:
    raw_local = preview.get("local")
    local: dict[str, Any] = raw_local if isinstance(raw_local, dict) else {}
    local_end = local.get("end")
    if isinstance(start, str) and start.strip():
        start_day = dt.date.fromisoformat(start.strip())
    elif isinstance(start, dt.date):
        start_day = start
    elif local_end:
        start_day = dt.date.fromisoformat(str(local_end)[:10]) + dt.timedelta(days=1)
    else:
        from quantide.config.settings import get_epoch

        start_day = get_epoch()
    if isinstance(end, str) and end.strip():
        end_day = dt.date.fromisoformat(end.strip())
    elif isinstance(end, dt.date):
        end_day = end
    else:
        from quantide.core.market_time import market_today

        end_day = market_today()
    return start_day, max(start_day, end_day)


def _launch_sync(task_id: str) -> None:
    from quantide.service.data_sync import data_sync_service

    thread = threading.Thread(
        target=data_sync_service.run,
        args=(task_id,),
        name=f"provider-append-sync-{task_id[:8]}",
        daemon=True,
    )
    thread.start()


def _build_append_params(
    capabilities: tuple[Any, ...],
    switch_id: str,
    provider_id: str,
    preview: dict[str, Any],
    start: str | dt.date | None,
    end: str | dt.date | None,
) -> tuple[Any, dt.date, dt.date, list[str]]:
    from quantide.service.data_sync import SyncParams

    start_day, end_day = _append_start(preview, start, end)
    has_30m = any(capability.dataset == "bars:30m" for capability in capabilities)
    stages = ["calendar", "stock_list", "daily_bars"]
    if has_30m:
        stages.append("minute_bars")
    params = SyncParams(
        start_day,
        end_day,
        include_minute=has_30m,
        stages=stages,
        origin=f"{ORIGIN_PREFIX}{switch_id}",
        provider_id=provider_id,
    )
    return params, start_day, end_day, stages


def _start_append_sync(
    provider_id: str,
    capabilities: tuple[Any, ...],
    switch_id: str,
    preview: dict[str, Any],
    *,
    start: str | dt.date | None,
    end: str | dt.date | None,
    start_sync: bool,
) -> dict[str, Any]:
    from quantide.service.data_sync import data_sync_service

    params, start_day, end_day, stages = _build_append_params(
        capabilities, switch_id, provider_id, preview, start, end
    )
    task = data_sync_service.create_task(params)
    # Never tear down an unrelated running sync; leave this append task
    # pending for the jobs page instead of launching into the single runner.
    launched = bool(start_sync) and not data_sync_service.is_running
    if launched:
        _launch_sync(task.task_id)
    return {
        "task_id": task.task_id,
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
        "stages": stages,
        "provider_id": provider_id,
        "launched": launched,
    }


def _rollback(
    record: dict[str, Any],
    *,
    registry_snapshot: tuple[Path, bytes | None] | None,
    backups: dict[str, str],
    backup_dir: str | None,
) -> dict[str, Any]:
    restored: list[str] = []
    try:
        if backups:
            restore_daily_backups(backups)
            restored.append("factor_data")
        if registry_snapshot is not None:
            _restore_registry(*registry_snapshot)
            restored.append("registry")
    finally:
        if backup_dir:
            shutil.rmtree(backup_dir, ignore_errors=True)
    return {"restored": restored}


def _finish_failed(
    record: dict[str, Any],
    message: str,
    *,
    registry_snapshot: tuple[Path, bytes | None] | None = None,
    backups: dict[str, str] | None = None,
    backup_dir: str | None = None,
    rollback_possible: bool = False,
) -> dict[str, Any]:
    record["status"] = "failed"
    record["error"] = message
    record["finished_at"] = _now()
    if rollback_possible and (registry_snapshot is not None or backups):
        rollback = _rollback(
            record,
            registry_snapshot=registry_snapshot,
            backups=dict(backups or {}),
            backup_dir=backup_dir,
        )
        record["rolled_back"] = bool(rollback["restored"])
        record["rollback"] = rollback
        _step(record, "rollback", "ok" if rollback["restored"] else "skipped", "已回滚已写入的改动")
    elif backup_dir:
        shutil.rmtree(backup_dir, ignore_errors=True)
    _persist_record(record)
    return record


@dataclass
class _SwitchTarget:
    fingerprint: str
    state: Any
    provider: Any
    keys: list[str]


@dataclass
class _SwitchMutation:
    backups: dict[str, str] = field(default_factory=dict)
    backup_dir: str | None = None
    registry_snapshot: tuple[Path, bytes | None] | None = None


def _new_record(provider_id: str, *, status: str = "running") -> dict[str, Any]:
    stamp = _now()
    return {
        "switch_id": uuid.uuid4().hex[:16],
        "provider_id": provider_id,
        "status": status,
        "started_at": stamp,
        "finished_at": stamp if status == "deferred" else "",
        "steps": [],
        "coverage": None,
        "factor_rebase": None,
        "enabled_keys": [],
        "previous_owners": {},
        "sync_task": None,
        "error": "",
        "rolled_back": False,
    }


def _recover_stale_switches() -> None:
    stale = [item for item in _load_journal() if item.get("status") == "running"]
    for item in stale:
        item["status"] = "failed"
        item["error"] = "上次切换进程中断，未完成；可重试"
        item["finished_at"] = _now()
        _persist_record(item)


def _fail_step(
    record: dict[str, Any], name: str, message: str, **finish_kwargs: Any
) -> dict[str, Any]:
    _step(record, name, "failed", message)
    return _finish_failed(record, message, **finish_kwargs)


def _current_fingerprint(provider_id: str, directory: str | Path | None) -> tuple[str | None, str]:
    from quantide.service.provider_service import _require_current_pass

    try:
        return _require_current_pass(provider_id, directory), ""
    except (ProviderRegistryError, ValueError) as exc:
        return None, str(exc)


def _resolve_target(
    provider_id: str, directory: str | Path | None
) -> tuple[_SwitchTarget | None, str]:
    fingerprint, error = _current_fingerprint(provider_id, directory)
    if error:
        return None, error
    if fingerprint is None:
        return None, f"Provider {provider_id} 尚未注册，请先完成风洞并注册"
    state = load_registry()
    provider_record = state.providers.get(provider_id)
    if provider_record is None:
        return None, f"Provider {provider_id} 的注册记录不存在"
    try:
        keys = _target_keys(provider_record.capabilities)
        if not keys:
            raise ValueError("Provider 未声明任何数据集切片")
    except (ValueError, ProviderRegistryError) as exc:
        return None, str(exc)
    return _SwitchTarget(fingerprint, state, provider_record, keys), ""


def _all_owned(target: _SwitchTarget, provider_id: str) -> bool:
    return all(target.state.enabled.get(key) == provider_id for key in target.keys)


def _preview_findings(
    provider_id: str,
    directory: str | Path | None,
    data_home: str | Path | None,
    timeout: float | None,
    provider_record: Any,
) -> tuple[dict[str, Any], str]:
    preview = preview_provider(
        provider_id,
        directory=directory,
        data_home=data_home,
        timeout=timeout,
        use_cache=False,
    )
    if preview.get("status") == "error":
        return preview, str(preview.get("message") or "Provider 预检失败")
    raw_metadata = preview.get("metadata")
    metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    source_hash = metadata.get("source_hash")
    if source_hash and source_hash != provider_record.source_hash:
        return (
            preview,
            "Provider 源码在预检期间发生变化（STALE），请重新 check/register 后再接入",
        )
    blocker = _coverage_blocker(preview)
    return preview, blocker


def _record_preflight_ok(record: dict[str, Any], preview: dict[str, Any]) -> None:
    coverage = preview.get("coverage") or {}
    factor = preview.get("factor") or {}
    warnings = list(coverage.get("warning_texts") or [])
    summary = (
        f"预检通过：必需数据集与日线字段齐全；重叠复权资产 {len(factor.get('assets') or [])} 个"
    )
    if warnings:
        summary += "；提示：" + "；".join(str(item) for item in warnings)
    _step(record, "preflight", "ok", summary, warnings=warnings)


def _perform_rebase(
    record: dict[str, Any],
    preview: dict[str, Any],
    data_home: str | Path | None,
    mutation: _SwitchMutation,
) -> bool:
    factor = preview.get("factor") or {}
    assets = [item for item in (factor.get("assets") or []) if isinstance(item, dict)]
    multipliers = {
        str(item["asset"]): float(item["multiplier"])
        for item in assets
        if item.get("asset") and item.get("multiplier") is not None
    }
    try:
        mutation.backup_dir = tempfile.mkdtemp(prefix="millionaire-provider-rebase-")
        rebased = rebase_daily_adjust(
            multipliers,
            normalize_data_home(data_home),
            backup_dir=mutation.backup_dir,
        )
        mutation.backups = dict(rebased.get("backups") or {})
        counts = dict(rebased.get("rewritten_rows") or {})
        for item in assets:
            item["rewritten_rows"] = int(counts.get(str(item["asset"]), 0))
        record["factor_rebase"] = {**factor, "assets": assets}
        converted = "、".join(
            f"{asset}×{multiplier:.8g}" for asset, multiplier in multipliers.items()
        )
        message = f"已换算 {converted}" if multipliers else "本地没有需要换算的历史复权因子"
        _step(record, "factor_rebase", "ok", message, rewritten_rows=counts)
        return True
    except Exception as exc:
        message = f"复权因子换算失败，未启用新 Provider：{exc}"
        _step(record, "factor_rebase", "failed", message)
        _finish_failed(
            record,
            message,
            backups=mutation.backups,
            backup_dir=mutation.backup_dir,
        )
        return False


def _enable_target_key(provider_id: str, key: str, fingerprint: str) -> None:
    parts = key.split("|")
    dataset = parts[0]
    market = parts[1] if len(parts) > 1 else ""
    interval = parts[2] if len(parts) > 2 else "-"
    enable_provider(
        provider_id,
        dataset=dataset,  # type: ignore[arg-type]
        market=market,
        interval=interval if dataset.startswith("bars:") else None,
        expected_fingerprint=fingerprint,
    )


def _perform_enable(
    record: dict[str, Any],
    target: _SwitchTarget,
    provider_id: str,
    fingerprint: str,
    mutation: _SwitchMutation,
) -> bool:
    mutation.registry_snapshot = _registry_snapshot()
    record["previous_owners"] = {
        key: target.state.enabled[key] for key in target.keys if key in target.state.enabled
    }
    try:
        for key in target.keys:
            _enable_target_key(provider_id, key, fingerprint)
    except Exception as exc:
        message = f"启用 Provider 失败，已回滚：{exc}"
        _step(record, "enable", "failed", message)
        _finish_failed(
            record,
            message,
            registry_snapshot=mutation.registry_snapshot,
            backups=mutation.backups,
            backup_dir=mutation.backup_dir,
            rollback_possible=True,
        )
        return False
    record["enabled_keys"] = list(target.keys)
    _step(record, "enable", "ok", f"已启用 {len(target.keys)} 个切片", keys=target.keys)
    return True


def _record_cancel_step(record: dict[str, Any], provider_id: str, target: _SwitchTarget) -> None:
    switched = {capability.dataset for capability in target.provider.capabilities}
    cancelled = _cancel_overlapping_tasks(provider_id, switched)
    cancel_detail = {key: value for key, value in cancelled.items() if key != "message"}
    _step(
        record,
        "cancel_old_tasks",
        "ok",
        str(cancelled.get("message") or ""),
        **cancel_detail,
    )


def _perform_append_sync(
    record: dict[str, Any],
    target: _SwitchTarget,
    provider_id: str,
    preview: dict[str, Any],
    mutation: _SwitchMutation,
    *,
    start: str | dt.date | None,
    end: str | dt.date | None,
    start_sync: bool,
) -> bool:
    try:
        sync = _start_append_sync(
            provider_id,
            tuple(target.provider.capabilities),
            str(record["switch_id"]),
            preview,
            start=start,
            end=end,
            start_sync=start_sync,
        )
    except Exception as exc:
        message = f"启动增量同步失败，已回滚：{exc}"
        _step(record, "start_sync", "failed", message)
        _finish_failed(
            record,
            message,
            registry_snapshot=mutation.registry_snapshot,
            backups=mutation.backups,
            backup_dir=mutation.backup_dir,
            rollback_possible=True,
        )
        return False
    record["sync_task"] = sync
    _step(
        record,
        "start_sync",
        "ok" if start_sync else "skipped",
        (
            f"已启动仅追加新数据的同步任务 {sync['task_id']}"
            if start_sync
            else f"已创建待运行同步任务 {sync['task_id']}"
        ),
        **sync,
    )
    return True


def _verify_and_finish(
    record: dict[str, Any],
    target: _SwitchTarget,
    provider_id: str,
    mutation: _SwitchMutation,
) -> bool:
    verified = load_registry()
    missing = [key for key in target.keys if verified.enabled.get(key) != provider_id]
    if missing:
        message = "启用后校验失败，缺少归属：" + "、".join(missing) + "；已回滚"
        _step(record, "verify", "failed", message)
        _finish_failed(
            record,
            message,
            registry_snapshot=mutation.registry_snapshot,
            backups=mutation.backups,
            backup_dir=mutation.backup_dir,
            rollback_possible=True,
        )
        return False
    _step(record, "verify", "ok", f"全部 {len(target.keys)} 个切片已归 {provider_id}")
    record["status"] = "succeeded"
    record["finished_at"] = _now()
    _persist_record(record)
    if mutation.backup_dir:
        shutil.rmtree(mutation.backup_dir, ignore_errors=True)
    return True


def connect_provider(
    provider_id: str,
    *,
    directory: str | Path | None = None,
    data_home: str | Path | None = None,
    start: str | dt.date | None = None,
    end: str | dt.date | None = None,
    start_sync: bool = True,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Connect/switch to ``provider_id`` transactionally; never raises for gates."""
    provider_id = str(provider_id or "").strip()
    with _SWITCH_LOCK:
        _recover_stale_switches()
        record = _new_record(provider_id)
        _persist_record(record)
        target, error = _resolve_target(provider_id, directory)
        if target is None:
            return _fail_step(record, "preflight", error)
        if _all_owned(target, provider_id):
            record["enabled_keys"] = list(target.keys)
            record["status"] = "succeeded"
            record["finished_at"] = _now()
            _step(record, "verify", "ok", "所有声明切片已由该 Provider 提供，无需重复接入")
            return record

        preview, error = _preview_findings(
            provider_id, directory, data_home, timeout, target.provider
        )
        record["coverage"] = preview.get("coverage")
        record["factor_rebase"] = preview.get("factor")
        if error:
            return _fail_step(record, "preflight", error)
        _record_preflight_ok(record, preview)

        fingerprint, error = _current_fingerprint(provider_id, directory)
        if error or fingerprint is None:
            message = error or "Provider 当前指纹不可用（STALE），请重新 check/register"
            return _fail_step(record, "preflight", message)

        mutation = _SwitchMutation()
        if not _perform_rebase(record, preview, data_home, mutation):
            return record
        if not _perform_enable(record, target, provider_id, fingerprint, mutation):
            return record
        _record_cancel_step(record, provider_id, target)
        if not _perform_append_sync(
            record,
            target,
            provider_id,
            preview,
            mutation,
            start=start,
            end=end,
            start_sync=start_sync,
        ):
            return record
        _verify_and_finish(record, target, provider_id, mutation)
        return record


def defer_provider(provider_id: str) -> dict[str, Any]:
    """Remember that the user chose "稍后切换" so the studio panel stays quiet.

    A later connect/switch still works from the settings page; this marker is
    not a gate and never changes registry ownership.
    """
    provider_id = str(provider_id or "").strip()
    if not provider_id:
        raise ProviderSwitchError("缺少 provider_id")
    with _SWITCH_LOCK:
        record = _new_record(provider_id, status="deferred")
        _persist_record(record)
    return record


def retry_switch(switch_id: str, **kwargs: Any) -> dict[str, Any]:
    """Retry a failed switch by its journal id using the same provider."""
    record = next((item for item in _load_journal() if item.get("switch_id") == switch_id), None)
    if record is None:
        raise ProviderSwitchError(f"找不到切换记录：{switch_id}")
    return connect_provider(str(record.get("provider_id") or ""), **kwargs)


__all__ = [
    "JOURNAL_NAME",
    "ORIGIN_PREFIX",
    "ProviderSwitchError",
    "clear_preview_cache",
    "connect_provider",
    "defer_provider",
    "journal_path",
    "latest_switch",
    "list_switches",
    "preview_provider",
    "retry_switch",
]
