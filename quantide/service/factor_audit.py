"""Persisted wind-tunnel records and five-state badge views."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from quantide.audit.factor import FACTOR_AUDIT_VERSION, factor_config_hash
from quantide.audit.future import frame_digest
from quantide.audit.models import AuditReport, canonical_hash
from quantide.audit.plugin_factor import PLUGIN_AUDIT_VERSION, plugin_config_hash
from quantide.audit.store import ReportStore
from quantide.config.paths import get_app_config_dir
from quantide.core.atomic_files import write_json
from quantide.factors.alpha import FEATURE_COLS
from quantide.factors.plugins import FactorPlugin, discover_factor_plugins
from quantide.factors.registry import (
    catalog_version,
    external_feature_ids,
    factor_version,
    resolve_feature_selection,
)

BadgeStatus = Literal["PASS", "FAIL", "INCONCLUSIVE", "STALE", "UNVERIFIED"]

_RECORD_FILE = "wind-tunnel-records.json"
_BINDING_FILE = "backtest-audit-bindings.json"
_LOCK = threading.RLock()
_DATA_HASH_CACHE: dict[tuple[str, str, str, str, str], str] = {}


@dataclass(frozen=True)
class WindTunnelBadgeView:
    """Current badge state for one factor or backtest target."""

    target_kind: Literal["factor", "backtest"]
    target_id: str
    badge_status: BadgeStatus
    run_id: str | None
    checked_at: str | None
    source_hash: str
    recorded_source_hash: str | None
    data_hash: str
    config_hash: str
    check_items: tuple[dict[str, object], ...] = field(default_factory=tuple)
    first_difference_summary: str | None = None
    recorded_data_hash: str | None = None
    recorded_config_hash: str | None = None
    data_end: str | None = None
    recorded_data_end: str | None = None
    message: str = ""


def _record_path() -> Path:
    return get_app_config_dir() / _RECORD_FILE


def _load_records() -> dict[str, dict[str, Any]]:
    path = _record_path()
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"因子风洞记录损坏或无法读取：{path}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"因子风洞记录格式无效（非 JSON 对象）：{path}")
    records = payload.get("factors")
    if records is not None and not isinstance(records, dict):
        raise ValueError(f"因子风洞记录格式无效（factors 非对象）：{path}")
    return records if isinstance(records, dict) else {}


def _save_records(records: dict[str, dict[str, Any]]) -> None:
    write_json(_record_path(), {"schema_version": "1.0", "factors": records})


def _json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, float) and not (value == value and abs(value) != float("inf")):
        return None
    return value


def _data_signature() -> str:
    """Change detector for every local dataset that can affect audit evidence."""
    try:
        from quantide.config.settings import get_data_home

        root = Path(get_data_home())
        if not root.is_dir():
            return "uninitialized"
        digest = hashlib.sha256()
        files = sorted(
            path
            for path in root.rglob("*")
            if path.is_file() and path.suffix in {".parquet", ".json", ".db", ".sqlite"}
        )
        if not files:
            return "uninitialized"
        for item in files:
            try:
                stat = item.stat()
            except OSError:
                continue
            digest.update(str(item.relative_to(root)).encode())
            digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
        return digest.hexdigest()
    except Exception:
        return "unknown"


def _first_difference_summary(payload: dict[str, Any]) -> str | None:
    difference = payload.get("first_difference")
    if not isinstance(difference, dict):
        return None
    return (
        f"{difference.get('time') or '—'} · {difference.get('asset') or '—'} · "
        f"{difference.get('column') or '—'}：期望 {difference.get('expected')}，"
        f"实际 {difference.get('actual')}"
    )


def _check_items(payload: dict[str, Any]) -> tuple[dict[str, object], ...]:
    items = []
    for check in payload.get("checks") or []:
        if not isinstance(check, dict):
            continue
        items.append(
            {
                "id": str(check.get("check_id") or ""),
                "required": bool(check.get("required", False)),
                "status": str(check.get("status") or ""),
                "message": str(check.get("message") or ""),
            }
        )
    return tuple(items)


def remember_factor_audit(
    result: Any,
    *,
    data_start: dt.date | None,
    data_end: dt.date | None,
    cutoffs: tuple[dt.date, ...],
    modes: tuple[str, ...],
    seeds: tuple[int, ...],
) -> None:
    """Persist the latest badge record for one completed wind-tunnel run."""
    report: AuditReport = result.report
    payload = report.as_dict()
    record = {
        "factor_id": result.factor_id,
        "run_id": report.run_id,
        "status": report.status.value,
        "checked_at": report.generated_at,
        "source_hash": report.spec.source_hash,
        "config_hash": report.spec.config_hash,
        "data_hash": report.spec.data_hash,
        "oracle_version": report.spec.oracle_version,
        "data_signature": _data_signature(),
        "interval": report.spec.interval,
        "price_adjustment": str(
            (getattr(result, "metadata", {}) or {}).get("price_adjustment") or "hfq"
        ),
        "data_start": data_start.isoformat() if data_start else None,
        "data_end": data_end.isoformat() if data_end else None,
        "cutoffs": [value.isoformat() for value in cutoffs],
        "modes": list(modes),
        "seeds": list(seeds),
        "check_items": list(_check_items(payload)),
        "first_difference_summary": _first_difference_summary(payload),
    }
    with _LOCK:
        records = _load_records()
        records[result.factor_id] = _json_value(record)
        _save_records(records)


def _cutoff_dates(record: dict[str, Any]) -> tuple[dt.date | dt.datetime, ...]:
    """Read cutoffs losslessly so 30m time-of-day survives a badge round-trip."""
    values = record.get("cutoffs") or []
    dates: list[dt.date | dt.datetime] = []
    for value in values:
        text = str(value)
        try:
            parsed = dt.datetime.fromisoformat(text) if "T" in text else dt.date.fromisoformat(text)
        except ValueError:
            continue
        dates.append(parsed)
    return tuple(dates)


def _record_dates(record: dict[str, Any]) -> tuple[dt.date | None, dt.date | None]:
    def _parse(value: Any) -> dt.date | None:
        if not value:
            return None
        try:
            parsed = (
                dt.datetime.fromisoformat(str(value))
                if "T" in str(value)
                else dt.date.fromisoformat(str(value))
            )
        except ValueError:
            return None
        return parsed.date() if isinstance(parsed, dt.datetime) else parsed

    return _parse(record.get("data_start")), _parse(record.get("data_end"))


def _current_data_hash(record: dict[str, Any]) -> tuple[str, str | None]:
    signature = _data_signature()
    if record.get("data_signature") is None:
        return str(record.get("data_hash") or ""), record.get("data_end")
    if signature == record.get("data_signature"):
        return str(record.get("data_hash") or ""), record.get("data_end")
    start, end = _record_dates(record)
    if start is None or end is None:
        return signature, record.get("data_end")
    interval = str(record.get("interval") or "1d")
    price_adjustment = str(record.get("price_adjustment") or "hfq")
    key = (signature, start.isoformat(), end.isoformat(), interval, price_adjustment)
    with _LOCK:
        cached = _DATA_HASH_CACHE.get(key)
    if cached is not None:
        return cached, end.isoformat()
    try:
        from quantide.service.factor_wind_tunnel import load_wind_tunnel_frame

        frame = load_wind_tunnel_frame(
            start, end, interval=interval, price_adjustment=price_adjustment
        )
        digest = frame_digest(frame)
        latest = frame["date"].max()
        data_end = latest.isoformat() if isinstance(latest, dt.date) else end.isoformat()
    except Exception:
        digest = signature
        data_end = end.isoformat()
    with _LOCK:
        _DATA_HASH_CACHE[key] = digest
    return digest, data_end


def _current_config_hash(
    factor_id: str, record: dict[str, Any], plugin: FactorPlugin | None
) -> str:
    cutoffs = _cutoff_dates(record)
    modes = tuple(str(value) for value in record.get("modes") or ())
    seeds = tuple(int(value) for value in record.get("seeds") or (0,))
    try:
        if plugin is not None:
            return plugin_config_hash(
                plugin,
                cutoffs=cutoffs,
                modes=modes or ("zero", "extreme", "random"),
                seeds=seeds,
            )
        return factor_config_hash(
            factor_id,
            cutoffs=cutoffs,
            modes=modes or ("random", "zero", "extreme"),
            seeds=seeds,
        )
    except Exception:
        return ""


def _fingerprints_match(
    record: dict[str, Any],
    source_hash: str,
    config_hash: str,
    data_hash: str,
    oracle_version: str,
) -> bool:
    current = {
        "source_hash": source_hash,
        "config_hash": config_hash,
        "data_hash": data_hash,
        "oracle_version": oracle_version,
    }
    return all(value and value == record.get(name) for name, value in current.items())


def _badge_status(
    recorded_status: str,
    source_hash: str,
    config_hash: str,
    data_hash: str,
    oracle_version: str,
    record: dict[str, Any],
) -> BadgeStatus:
    if not _fingerprints_match(record, source_hash, config_hash, data_hash, oracle_version):
        return "STALE"
    if recorded_status == "FAIL":
        return "FAIL"
    if recorded_status == "PASS":
        return "PASS"
    return "INCONCLUSIVE"


def _optional_text(value: Any) -> str | None:
    return str(value or "") or None


def _record_badge(
    factor_id: str,
    record: dict[str, Any],
    plugin: FactorPlugin | None,
    current_source: str,
    bound_source_hash: str | None = None,
) -> WindTunnelBadgeView:
    data_hash, data_end = _current_data_hash(record)
    source_hash = bound_source_hash or current_source
    if bound_source_hash and record.get("source_hash") != bound_source_hash:
        return WindTunnelBadgeView(
            target_kind="factor",
            target_id=factor_id,
            badge_status="STALE",
            run_id=_optional_text(record.get("run_id")),
            checked_at=_optional_text(record.get("checked_at")),
            source_hash=source_hash,
            recorded_source_hash=_optional_text(record.get("source_hash")),
            data_hash=data_hash,
            recorded_data_hash=_optional_text(record.get("data_hash")),
            config_hash=str(record.get("config_hash") or ""),
            recorded_config_hash=_optional_text(record.get("config_hash")),
            check_items=tuple(
                dict(item) for item in record.get("check_items") or [] if isinstance(item, dict)
            ),
            first_difference_summary=_optional_text(record.get("first_difference_summary")),
            data_end=data_end,
            recorded_data_end=_optional_text(record.get("data_end")),
            message="回测绑定的因子版本与该体检记录不一致。",
        )
    config_hash = (
        str(record.get("config_hash") or "")
        if bound_source_hash and (plugin is None or plugin.source_hash != bound_source_hash)
        else _current_config_hash(factor_id, record, plugin)
    )
    oracle_version = PLUGIN_AUDIT_VERSION if plugin is not None else FACTOR_AUDIT_VERSION
    return WindTunnelBadgeView(
        target_kind="factor",
        target_id=factor_id,
        badge_status=_badge_status(
            str(record.get("status") or ""),
            source_hash,
            config_hash,
            data_hash,
            oracle_version,
            record,
        ),
        run_id=_optional_text(record.get("run_id")),
        checked_at=_optional_text(record.get("checked_at")),
        source_hash=source_hash,
        recorded_source_hash=_optional_text(record.get("source_hash")),
        data_hash=data_hash,
        recorded_data_hash=_optional_text(record.get("data_hash")),
        config_hash=config_hash,
        recorded_config_hash=_optional_text(record.get("config_hash")),
        check_items=tuple(
            dict(item) for item in record.get("check_items") or [] if isinstance(item, dict)
        ),
        first_difference_summary=_optional_text(record.get("first_difference_summary")),
        data_end=data_end,
        recorded_data_end=_optional_text(record.get("data_end")),
    )


def _record_from_report(payload: dict[str, Any], factor_id: str) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    return {
        "factor_id": factor_id,
        "run_id": payload.get("run_id"),
        "status": payload.get("status"),
        "checked_at": payload.get("generated_at"),
        "source_hash": payload.get("source_hash"),
        "config_hash": payload.get("config_hash"),
        "data_hash": payload.get("data_hash"),
        "oracle_version": payload.get("oracle_version"),
        "check_items": _check_items(payload),
        "first_difference_summary": _first_difference_summary(payload),
    }


def factor_wind_tunnel_badge(
    factor_id: str,
    *,
    bound_source_hash: str | None = None,
    bound_run_id: str | None = None,
) -> WindTunnelBadgeView:
    """Return the five-state badge, optionally bound to a historical backtest."""
    record = None if bound_source_hash or bound_run_id else _load_records().get(factor_id)
    if bound_run_id:
        try:
            record = _record_from_report(ReportStore().load(bound_run_id), factor_id)
        except (OSError, ValueError):
            record = None
    plugin = discover_factor_plugins().by_id(factor_id)
    current_source = bound_source_hash or factor_version(factor_id)
    if record is not None:
        return _record_badge(factor_id, record, plugin, current_source, bound_source_hash)
    return WindTunnelBadgeView(
        target_kind="factor",
        target_id=factor_id,
        badge_status="UNVERIFIED",
        run_id=None,
        checked_at=None,
        source_hash=current_source,
        recorded_source_hash=None,
        data_hash=_data_signature(),
        config_hash="",
        message="尚未运行风洞体检。",
    )


_STATUS_PRIORITY: tuple[BadgeStatus, ...] = (
    "FAIL",
    "STALE",
    "INCONCLUSIVE",
    "UNVERIFIED",
    "PASS",
)


def _aggregate_status(badges: list[WindTunnelBadgeView]) -> BadgeStatus:
    for status in _STATUS_PRIORITY:
        if any(badge.badge_status == status for badge in badges):
            return status
    return "UNVERIFIED"


def _binding_path() -> Path:
    return get_app_config_dir() / _BINDING_FILE


def _load_bindings() -> dict[str, Any]:
    path = _binding_path()
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    bindings = payload.get("bindings") if isinstance(payload, dict) else None
    return bindings if isinstance(bindings, dict) else {}


def _save_bindings(bindings: dict[str, Any]) -> None:
    write_json(_binding_path(), {"schema_version": "1.0", "bindings": bindings})


def backtest_audit_binding(portfolio_id: str) -> dict[str, Any] | None:
    """Return the immutable experiment identity stored with a backtest."""
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        spec = strategy_runtime_manager._runtime_specs.get(f"backtest:{portfolio_id}")
        binding = (spec or {}).get("feature_audit")
        if isinstance(binding, dict):
            return binding
    except Exception:
        pass
    with _LOCK:
        binding = _load_bindings().get(portfolio_id)
    return binding if isinstance(binding, dict) else None


def _range_data_hash(start: str, end: str, interval: str) -> str:
    if not start or not end:
        return ""
    try:
        start_date = dt.date.fromisoformat(start)
        end_date = dt.date.fromisoformat(end)
        from quantide.service.factor_wind_tunnel import load_wind_tunnel_frame

        frame = load_wind_tunnel_frame(start_date, end_date, interval=interval)
        return frame_digest(frame)
    except Exception:
        return ""


def _strategy_supports_features(strategy_name: str) -> bool:
    if not strategy_name:
        return False
    try:
        from quantide.service.discovery import strategy_loader

        cls = strategy_loader.load_from_cache().get(strategy_name)
    except Exception:
        return False
    return bool(cls is not None and getattr(cls, "SUPPORTS_FEATURE_SELECTION", False))


def _selected_external_features(
    config: dict[str, Any],
    interval: str,
    *,
    strategy_name: str = "",
) -> list[str]:
    if "features" not in config and not _strategy_supports_features(strategy_name):
        return []
    try:
        selected = resolve_feature_selection(config.get("features"), interval)
    except ValueError:
        selected = [
            str(value) for value in config.get("features") or [] if str(value) not in FEATURE_COLS
        ]
    external = [name for name in selected if name not in FEATURE_COLS]
    if not external and config.get("features") is None and interval in ("1d", "30m", "1M"):
        external = external_feature_ids(None, interval)
    return external


def _scope_covers(record: dict[str, Any], binding: dict[str, Any]) -> bool:
    requested_start = str(binding.get("data_start") or "")
    requested_end = str(binding.get("data_end") or "")
    recorded_start = str(record.get("data_start") or "")
    recorded_end = str(record.get("data_end") or "")
    if not requested_start or not requested_end:
        return True
    if not recorded_start or not recorded_end:
        return False
    return recorded_start <= requested_start and recorded_end >= requested_end


def _matching_audit_run_ids(binding: dict[str, Any]) -> dict[str, str]:
    if not binding.get("data_hash"):
        return {}
    records = _load_records()
    matched: dict[str, str] = {}
    for factor_id, version in (binding.get("factor_versions") or {}).items():
        record = records.get(factor_id)
        if not isinstance(record, dict):
            continue
        same_evidence = (
            record.get("source_hash") == version
            and record.get("data_hash") == binding["data_hash"]
            and _scope_covers(record, binding)
        )
        run_id = str(record.get("run_id") or "")
        if same_evidence and run_id:
            matched[factor_id] = run_id
    return matched


def feature_audit_binding(
    config: dict[str, Any],
    interval: str,
    *,
    strategy_name: str = "",
    start_date: str = "",
    end_date: str = "",
    run_id: str = "",
    model_ref: str = "",
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Freeze the exact external factors, data range, config and model reference."""
    external = _selected_external_features(config, interval, strategy_name=strategy_name)
    binding: dict[str, Any] = {
        "features": external,
        "factor_versions": {factor_id: factor_version(factor_id) for factor_id in external},
        "catalog_version": catalog_version(),
        "interval": interval,
        "config_hash": canonical_hash(_json_value(config)),
        "data_start": str(start_date or ""),
        "data_end": str(end_date or ""),
        "run_id": str(run_id or ""),
        "model_ref": str(model_ref or config.get("_model_ref") or ""),
        "diagnostics": _json_value(diagnostics or {}),
        "data_hash": _range_data_hash(str(start_date or ""), str(end_date or ""), interval),
        "data_signature": _data_signature(),
        "audit_run_ids": {},
    }
    binding["audit_run_ids"] = _matching_audit_run_ids(binding)
    binding["audit_evidence"] = {
        factor_id: {
            "status": "MATCHED" if factor_id in binding["audit_run_ids"] else "MISSING",
            "run_id": binding["audit_run_ids"].get(factor_id, ""),
        }
        for factor_id in external
    }
    return binding


def record_backtest_audit_binding(
    portfolio_id: str,
    config: dict[str, Any],
    interval: str,
    *,
    start_date: str = "",
    end_date: str = "",
    run_id: str = "",
    model_ref: str = "",
    diagnostics: dict[str, Any] | None = None,
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Freeze identity before execution and append only observed facts afterwards."""
    with _LOCK:
        bindings = _load_bindings()
        existing = bindings.get(portfolio_id)
        if binding is None and isinstance(existing, dict):
            frozen = dict(existing)
        else:
            frozen = (
                dict(binding)
                if binding is not None
                else feature_audit_binding(
                    config,
                    interval,
                    start_date=start_date,
                    end_date=end_date,
                    run_id=run_id,
                    model_ref=model_ref,
                    diagnostics=diagnostics,
                )
            )
        if model_ref:
            frozen["model_ref"] = str(model_ref)
        if diagnostics is not None:
            frozen["diagnostics"] = _json_value(diagnostics)
        if run_id:
            frozen["run_id"] = str(run_id)
        bindings[portfolio_id] = _json_value(frozen)
        _save_bindings(bindings)
    _persist_updated_binding(portfolio_id, frozen)
    return frozen


def _fresh_audit_run_ids(
    versions: dict[str, Any], records: dict[str, Any], run_ids: dict[str, str]
) -> tuple[dict[str, str], bool]:
    updated = dict(run_ids)
    changed = False
    for factor_id, version in versions.items():
        record = records.get(factor_id)
        if not isinstance(record, dict) or record.get("source_hash") != version:
            continue
        run_id = str(record.get("run_id") or "")
        if run_id and updated.get(factor_id) != run_id:
            updated[factor_id] = run_id
            changed = True
    return updated, changed


def _persist_updated_binding(portfolio_id: str, binding: dict[str, Any]) -> None:
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        spec = strategy_runtime_manager._runtime_specs.get(f"backtest:{portfolio_id}")
        if spec is not None:
            spec["feature_audit"] = binding
            strategy_runtime_manager._save_specs()
    except Exception:
        pass
    with _LOCK:
        bindings = _load_bindings()
        if portfolio_id in bindings:
            bindings[portfolio_id] = _json_value(binding)
            _save_bindings(bindings)


def bind_backtest_audit_records(portfolio_id: str) -> dict[str, Any] | None:
    """Return frozen evidence; never rewrite historical audit identities."""
    return backtest_audit_binding(portfolio_id)


#: Association key written only by the strict source-interval ablation runner.
STRICT_ATTRIBUTION_KEY = "strict_attribution"


def record_strict_attribution(
    portfolio_id: str,
    *,
    experiment_id: str,
    role: str,
    attribution: dict[str, Any],
    runs: dict[str, dict[str, Any]],
) -> bool:
    """Attach one completed strict report's verified attribution to a run.

    This reuses the existing per-portfolio audit binding (the same immutable
    record ``_freeze_experiment_binding`` already writes) instead of adding a
    parallel store.  Only the strict runner calls it, after the report passed
    its own contract validation, so a reader can trust the association without
    re-running the ablation.  Returns ``False`` when the run has no binding, so
    a caller cannot manufacture an association for an arbitrary portfolio.
    """
    binding = backtest_audit_binding(portfolio_id)
    if not isinstance(binding, dict):
        return False
    association = {
        "experiment_id": str(experiment_id or ""),
        "role": str(role or ""),
        "attribution": _json_value(attribution),
        "runs": {
            str(label): {
                "portfolio_id": str((payload or {}).get("portfolio_id") or ""),
                "preset_id": str((payload or {}).get("preset_id") or ""),
                "model_ref": str((payload or {}).get("model_ref") or ""),
            }
            for label, payload in runs.items()
        },
    }
    updated = {**binding, STRICT_ATTRIBUTION_KEY: association}
    _persist_updated_binding(portfolio_id, updated)
    return True


def _owned_by_profile(portfolio_id: str, binding: dict[str, Any]) -> bool:
    """Require the binding's frozen run id and a local record for this profile."""
    if str(binding.get("run_id") or "") != portfolio_id:
        return False
    try:
        from quantide.data.sqlite import db

        return db.get_portfolio(portfolio_id) is not None
    except Exception:
        return False


def _side_run_ids(runs: Any) -> dict[str, str] | None:
    """Return both non-empty, distinct side run ids, or ``None``."""
    if not isinstance(runs, dict):
        return None
    run_ids: dict[str, str] = {}
    for label in ("baseline", "variant"):
        run = runs.get(label)
        if not isinstance(run, dict):
            return None
        run_id = str(run.get("portfolio_id") or "")
        if not run_id:
            return None
        run_ids[label] = run_id
    return None if run_ids["baseline"] == run_ids["variant"] else run_ids


def _complete_association(association: Any, portfolio_id: str) -> bool:
    """Accept only a structurally complete, role-consistent association.

    The opened record must be the run its declared ``role`` points at, and the
    two side run ids must be non-empty and distinct, so flipping ``role`` or
    reusing one id for both sides cannot relabel a record.  Every nested value
    the renderer will read (``sides.baseline``/``sides.variant``) must be a
    mapping; a hand-edited scalar is rejected here instead of reaching the page.
    """
    if not isinstance(association, dict):
        return False
    role = str(association.get("role") or "")
    if role not in {"baseline", "variant"}:
        return False
    attribution = association.get("attribution")
    if not str(association.get("experiment_id") or "") or not isinstance(attribution, dict):
        return False
    sides = attribution.get("sides")
    if not isinstance(sides, dict):
        return False
    if not all(isinstance(sides.get(label), dict) for label in ("baseline", "variant")):
        return False
    run_ids = _side_run_ids(association.get("runs"))
    return run_ids is not None and run_ids[role] == portfolio_id


def strict_attribution_binding(portfolio_id: str) -> dict[str, Any] | None:
    """Return the trusted strict-ablation association for one backtest.

    The reader only accepts a structurally complete association: an experiment
    id, a role, a verified ``attribution`` block with per-side status, and the
    two run portfolio ids the strict runner actually executed.  Anything else
    (a legacy run, a wrong id, a hand-edited partial dict) reads as ``None`` so
    the report route stays silent instead of showing unverified numbers.
    """
    binding = backtest_audit_binding(portfolio_id)
    if not isinstance(binding, dict) or not _owned_by_profile(portfolio_id, binding):
        return None
    association = binding.get(STRICT_ATTRIBUTION_KEY)
    return association if _complete_association(association, portfolio_id) else None


def _backtest_features(portfolio_id: str) -> list[str] | None:
    _, config = _backtest_run_context(portfolio_id)
    features = config.get("features")
    return [str(value) for value in features] if isinstance(features, list) else None


def _backtest_run_context(portfolio_id: str) -> tuple[str, dict[str, Any]]:
    try:
        from quantide.service.strategy_runtime import strategy_runtime_manager

        run = strategy_runtime_manager.get_backtest_run_or_resolve(portfolio_id)
        if run is not None:
            return str(run.strategy_name or ""), dict(run.config or {})
        spec = strategy_runtime_manager._runtime_specs.get(f"backtest:{portfolio_id}")
        if isinstance(spec, dict):
            return str(spec.get("strategy_name") or ""), dict(spec.get("config") or {})
        return "", {}
    except Exception:
        return "", {}


def backtest_factor_ids(portfolio_id: str) -> list[str]:
    """Return the external factors used by one backtest.

    Deleted plugins stay in the result so their persisted report can be
    invalidated instead of silently disappearing from the aggregate badge.
    """
    strategy_name, run_config = _backtest_run_context(portfolio_id)
    if (
        strategy_name
        and "features" not in run_config
        and not _strategy_supports_features(strategy_name)
    ):
        return []
    binding = backtest_audit_binding(portfolio_id)
    if binding is not None:
        return [str(value) for value in binding.get("features") or []]
    features = _backtest_features(portfolio_id)
    if features is None:
        return external_feature_ids(None) if _strategy_supports_features(strategy_name) else []
    return [factor_id for factor_id in features if factor_id not in FEATURE_COLS]


def backtest_wind_tunnel_badge(portfolio_id: str) -> WindTunnelBadgeView:
    """Aggregate the latest factor audits used by one backtest."""
    binding = backtest_audit_binding(portfolio_id)
    selected = backtest_factor_ids(portfolio_id)
    if binding is None and selected:
        return WindTunnelBadgeView(
            target_kind="backtest",
            target_id=portfolio_id,
            badge_status="STALE",
            run_id=None,
            checked_at=None,
            source_hash="",
            recorded_source_hash=None,
            data_hash=_data_signature(),
            config_hash="",
            message="回测记录缺少不可变因子版本身份，需重新回测。",
        )
    if not selected:
        return WindTunnelBadgeView(
            target_kind="backtest",
            target_id=portfolio_id,
            badge_status="UNVERIFIED",
            run_id=None,
            checked_at=None,
            source_hash="",
            recorded_source_hash=None,
            data_hash=_data_signature(),
            config_hash="",
            message="该回测未使用外部因子，暂无因子风洞证据。",
        )
    versions = (binding or {}).get("factor_versions") or {}
    run_ids = (binding or {}).get("audit_run_ids") or {}
    badges = [
        factor_wind_tunnel_badge(
            factor_id,
            bound_source_hash=str(versions.get(factor_id) or "") or None,
            bound_run_id=str(run_ids.get(factor_id) or "") or None,
        )
        for factor_id in selected
    ]
    status = _aggregate_status(badges)
    check_items = tuple(
        {
            "id": badge.target_id,
            "required": True,
            "status": badge.badge_status,
            "message": badge.message or badge.first_difference_summary or "",
        }
        for badge in badges
    )
    return WindTunnelBadgeView(
        target_kind="backtest",
        target_id=portfolio_id,
        badge_status=status,
        run_id=next((badge.run_id for badge in badges if badge.run_id), None),
        checked_at=next((badge.checked_at for badge in badges if badge.checked_at), None),
        source_hash=canonical_hash([badge.source_hash for badge in badges]),
        recorded_source_hash=canonical_hash([badge.recorded_source_hash for badge in badges]),
        data_hash=canonical_hash([badge.data_hash for badge in badges]),
        config_hash=canonical_hash([badge.config_hash for badge in badges]),
        check_items=check_items,
        first_difference_summary=next(
            (badge.first_difference_summary for badge in badges if badge.first_difference_summary),
            None,
        ),
        message="按回测使用的外部因子汇总。",
    )


def latest_report_payload(
    record: dict[str, Any] | None = None, *, factor_id: str = ""
) -> dict[str, Any] | None:
    """Load the persisted audit report referenced by the latest record."""
    payload = record or _load_records().get(factor_id)
    if not isinstance(payload, dict):
        return None
    run_id = str(payload.get("run_id") or "")
    if not run_id:
        return None
    try:
        return ReportStore().load(run_id)
    except (OSError, ValueError):
        return None


def report_markdown(payload: dict[str, Any]) -> str:
    """Render one audit report as a stable Markdown evidence artifact."""
    lines = [
        "# 风洞体检报告",
        "",
        f"- run_id: `{payload.get('run_id') or '—'}`",
        f"- status: **{payload.get('status') or '—'}**",
        f"- generated_at: {payload.get('generated_at') or '—'}",
        f"- source_hash: `{payload.get('source_hash') or '—'}`",
        f"- config_hash: `{payload.get('config_hash') or '—'}`",
        f"- data_hash: `{payload.get('data_hash') or '—'}`",
        "",
        "## 检查项",
        "",
    ]
    for check in payload.get("checks") or []:
        if not isinstance(check, dict):
            continue
        lines.append(
            f"- **{check.get('check_id')}**: {check.get('status')} "
            f"{check.get('message') or ''}".rstrip()
        )
    difference = payload.get("first_difference")
    if isinstance(difference, dict):
        lines.extend(
            [
                "",
                "## 首次差异",
                "",
                f"- 时间: {difference.get('time')}",
                f"- 证券: {difference.get('asset')}",
                f"- 字段: {difference.get('column')}",
                f"- 期望: {difference.get('expected')}",
                f"- 实际: {difference.get('actual')}",
            ]
        )
    return "\n".join(lines) + "\n"


__all__ = [
    "BadgeStatus",
    "WindTunnelBadgeView",
    "backtest_audit_binding",
    "bind_backtest_audit_records",
    "backtest_factor_ids",
    "backtest_wind_tunnel_badge",
    "factor_wind_tunnel_badge",
    "feature_audit_binding",
    "record_backtest_audit_binding",
    "record_strict_attribution",
    "latest_report_payload",
    "remember_factor_audit",
    "report_markdown",
    "strict_attribution_binding",
]
