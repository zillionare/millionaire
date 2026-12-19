"""Provider discovery, registry persistence and single-provider enablement.

The registry is the only place that records which provider serves which
(dataset, market, interval).  Every key is single-market and single-interval so
two providers can never silently cover the same slice.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_config_dir
from quantide.core.atomic_files import write_json
from quantide.core.kernel_lock import acquire_persistent_lock
from quantide.data.datasets.ports import (
    DatasetCapability,
    DatasetRequest,
    capability_from_payload,
    capability_payload,
)
from quantide.data.datasets.schema import DatasetId, normalize_market

PROVIDER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
REGISTRY_SCHEMA_VERSION = "1.0"
REGISTRY_NAME = "registry.json"
#: Current-fingerprint statuses that may be enabled and synced.
USABLE_STATUSES = frozenset({"PASS", "ACCEPTED"})


class ProviderRegistryError(ValueError):
    """The registry file or an enable request is inconsistent."""

    cli_diagnostic_code = "PROVIDER_REGISTRY_ERROR"


@dataclass(frozen=True)
class ProviderRecord:
    """One registered provider with its last known verdict."""

    provider_id: str
    version: str
    source_hash: str
    sample_version: str
    checker_version: str
    fingerprint: str
    status: str
    checked_at: str
    capabilities: tuple[DatasetCapability, ...] = ()
    sample_digest: str = ""
    source_path: str = ""
    accepted_differences: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider_id": self.provider_id,
            "version": self.version,
            "source_hash": self.source_hash,
            "sample_version": self.sample_version,
            "sample_digest": self.sample_digest,
            "checker_version": self.checker_version,
            "fingerprint": self.fingerprint,
            "status": self.status,
            "checked_at": self.checked_at,
            "capabilities": [capability_payload(capability) for capability in self.capabilities],
        }
        if self.source_path:
            payload["source_path"] = self.source_path
        if self.accepted_differences is not None:
            payload["accepted_differences"] = dict(self.accepted_differences)
        return payload


@dataclass
class RegistryState:
    """In-memory mirror of the on-disk registry."""

    providers: dict[str, ProviderRecord] = field(default_factory=dict)
    enabled: dict[str, str] = field(default_factory=dict)
    enable_history: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "providers": {key: record.as_dict() for key, record in self.providers.items()},
            "enabled": dict(sorted(self.enabled.items())),
            "enable_history": list(self.enable_history),
        }


def provider_dir(value: str | Path | None = None) -> Path:
    """Resolve the provider plugin directory, rejecting the source checkout."""
    text = str(value or "").strip()
    candidate = Path(text) if text else get_app_config_dir() / "providers"
    return external_runtime_path(candidate)


def registry_path() -> Path:
    return get_app_config_dir() / "providers" / REGISTRY_NAME


def enable_key(dataset: DatasetId, market: str, interval: str | None = None) -> str:
    """Build the atomic single-market enable key ``dataset|market|interval``."""
    normalized = normalize_market(market)
    slot = interval if dataset.startswith("bars:") else "-"
    if dataset.startswith("bars:") and not slot:
        raise ProviderRegistryError(f"{dataset} 必须提供 interval")
    return f"{dataset}|{normalized}|{slot or '-'}"


def source_hash_for(path: Path) -> str:
    """Hash provider source so any edit invalidates the stored verdict."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sample_gate() -> tuple[str, str, str, str | None]:
    """Return current sample evidence and the checker version, or a problem.

    ``sample_digest`` alone only reflects the manifest's declared per-file
    hashes. ``verify_samples`` is the existing integrity contract that also
    checks the actual parquet bytes; a mismatch means no stored PASS can be
    trusted even when the manifest itself did not change.
    """
    from quantide.data.datasets.samples import verify_samples
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION

    try:
        manifest = verify_samples()
    except Exception as exc:  # any verification failure must fail closed
        return "", "", CHECKER_VERSION, f"样本集完整性校验失败：{exc}"
    return manifest.sample_version, manifest.sample_digest, CHECKER_VERSION, None


def currentness_reason(
    record: ProviderRecord,
    *,
    source_hash: str,
    capabilities: tuple[DatasetCapability, ...],
) -> str | None:
    """Full current-fingerprint verdict shared by enable, listing and sync."""
    sample_version, sample_digest, checker_version, problem = sample_gate()
    if problem is not None:
        return problem
    return stale_reason(
        record,
        source_hash=source_hash,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
        capabilities=capabilities,
    )


_REGISTRY_RESCUE = "请检查、修复或重置注册表文件 registry.json（即 providers 配置）后重试。"


def _registry_error(target: Path, detail: str) -> ProviderRegistryError:
    return ProviderRegistryError(f"注册表文件损坏（{detail}）：{target}。{_REGISTRY_RESCUE}")


def _validate_capability_entry(target: Path, entry: Any) -> DatasetCapability:
    if not isinstance(entry, dict):
        raise _registry_error(target, "capabilities 元素必须是 JSON 对象")
    if "markets" in entry and not (
        isinstance(entry["markets"], list)
        and all(isinstance(item, str) for item in entry["markets"])
    ):
        raise _registry_error(target, "capability.markets 必须是字符串列表")
    for list_field in ("sec_types", "fields"):
        if list_field in entry and not (
            isinstance(entry[list_field], list)
            and all(isinstance(item, str) for item in entry[list_field])
        ):
            raise _registry_error(target, f"capability.{list_field} 必须是字符串列表")
    if "units" in entry and entry["units"] is not None and not isinstance(entry["units"], dict):
        raise _registry_error(target, "capability.units 必须是 JSON 对象")
    capability = capability_from_payload(entry)
    if capability is None:
        raise _registry_error(target, f"无效的 capability 声明：{entry.get('dataset')!r}")
    return capability


def _parse_capabilities(payload: Any, target: Path) -> tuple[DatasetCapability, ...]:
    if payload is None:
        return ()
    if not isinstance(payload, list):
        raise _registry_error(target, "capabilities 必须是数组")
    return tuple(_validate_capability_entry(target, entry) for entry in payload)


def _opt_str(entry: dict[str, Any], field_name: str, target: Path, default: str = "") -> str:
    if field_name not in entry or entry[field_name] is None:
        return default
    value = entry[field_name]
    if not isinstance(value, str):
        raise _registry_error(target, f"{field_name} 必须是字符串")
    return value


def _parse_record(key: str, entry: dict[str, Any], target: Path) -> ProviderRecord:
    provider_id = _opt_str(entry, "provider_id", target, default=key) or key
    source_path = _opt_str(entry, "source_path", target)
    directory = _opt_str(entry, "directory", target)
    if not source_path and directory:
        source_path = str(Path(directory) / f"{provider_id}.py")
    caps_raw = entry["capabilities"] if "capabilities" in entry else None
    if "capabilities" in entry and caps_raw is None:
        raise _registry_error(target, "capabilities 必须是数组")
    accepted = entry.get("accepted_differences")
    if accepted is not None and not isinstance(accepted, dict):
        raise _registry_error(target, "accepted_differences 必须是 JSON 对象")
    return ProviderRecord(
        provider_id=provider_id,
        version=_opt_str(entry, "version", target),
        source_hash=_opt_str(entry, "source_hash", target),
        sample_version=_opt_str(entry, "sample_version", target),
        sample_digest=_opt_str(entry, "sample_digest", target),
        checker_version=_opt_str(entry, "checker_version", target),
        fingerprint=_opt_str(entry, "fingerprint", target),
        status=_opt_str(entry, "status", target),
        checked_at=_opt_str(entry, "checked_at", target),
        capabilities=_parse_capabilities(caps_raw, target),
        source_path=source_path,
        accepted_differences=accepted,
    )


def _parse_providers_section(payload: dict[str, Any], target: Path) -> dict[str, ProviderRecord]:
    if "providers" not in payload:
        return {}
    providers = payload["providers"]
    if not isinstance(providers, dict):
        raise _registry_error(target, "providers 必须是 JSON 对象")
    parsed: dict[str, ProviderRecord] = {}
    for key, entry in providers.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise _registry_error(target, f"providers[{key!r}] 必须是 JSON 对象")
        parsed[key] = _parse_record(key, entry, target)
    return parsed


def _parse_enabled_section(payload: dict[str, Any], target: Path) -> dict[str, str]:
    if "enabled" not in payload:
        return {}
    enabled = payload["enabled"]
    if not isinstance(enabled, dict):
        raise _registry_error(target, "enabled 必须是 JSON 对象")
    for key, value in enabled.items():
        if not isinstance(key, str) or not isinstance(value, str) or not value:
            raise _registry_error(target, f"enabled[{key!r}] 必须是非空字符串")
    return dict(enabled)


def _parse_history_section(payload: dict[str, Any], target: Path) -> list[dict[str, Any]]:
    if "enable_history" not in payload:
        return []
    history = payload["enable_history"]
    if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
        raise _registry_error(target, "enable_history 必须是 JSON 对象数组")
    return list(history)


def load_registry(path: Path | None = None) -> RegistryState:
    """Read the registry, distinguishing a missing file from a corrupt one (R-13).

    A missing file is a fresh install (empty state).  A file that exists but
    cannot be parsed or has invalid structural types raises
    :class:`ProviderRegistryError` with recovery instructions for ``registry.json``.
    """
    target = path or registry_path()
    payload = _read_registry_payload(target)
    return RegistryState(
        providers=_parse_providers_section(payload, target),
        enabled=_parse_enabled_section(payload, target),
        enable_history=_parse_history_section(payload, target),
    )


def _read_registry_payload(target: Path) -> dict[str, Any]:
    """Return the parsed registry object, or raise on a corrupt existing file."""
    if not target.exists():
        return {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _registry_error(target, f"无法解析 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise _registry_error(target, "顶层结构必须是 JSON 对象")
    return payload


def save_registry(state: RegistryState, path: Path | None = None) -> Path:
    target = path or registry_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json(target, state.as_dict())
    return target


def _lock_path(path: Path) -> Path:
    """Transaction lock, distinct from the one ``write_json`` takes itself."""
    return path.with_suffix(path.suffix + ".txn.lock")


def _guard_source_under_lock(source_path: Path | None, source_hash: str) -> None:
    """Fail closed if the source changed after the tunnel produced its verdict."""
    if source_path is None:
        return
    if source_hash_for(source_path) != source_hash:
        raise ProviderRegistryError(
            "Provider 源码在检查后发生变化，旧结论不能写入注册表；请重新 check/register"
        )


def _append_recheck(
    state: RegistryState,
    *,
    provider_id: str,
    existing: ProviderRecord | None,
    source_hash: str,
    stamp: str,
) -> None:
    """Record that a provider's source changed since its previous check."""
    if existing is not None and existing.source_hash != source_hash:
        state.enable_history.append(
            {
                "event": "recheck",
                "provider_id": provider_id,
                "previous_source_hash": existing.source_hash,
                "at": stamp,
            }
        )


def _guard_sample_under_lock(expected_sample: tuple[str, str, str] | None) -> None:
    """Fail closed if the verified sample evidence moved during the tunnel run."""
    if expected_sample is None:
        return
    sample_version, sample_digest, checker_version, problem = sample_gate()
    if problem is not None:
        raise ProviderRegistryError(f"样本集在检查后无法验证：{problem}")
    if (sample_version, sample_digest, checker_version) != expected_sample:
        raise ProviderRegistryError(
            "样本集在检查后发生变化，旧结论不能写入注册表；请重新 check/register"
        )


def _persist_record(
    path: Path | None,
    record: ProviderRecord,
    *,
    source_path: Path | None,
    expect_current_sample: bool,
) -> None:
    """Write one record under the transaction lock, guarding the evidence."""
    target = path or registry_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    expected_sample = (
        (record.sample_version, record.sample_digest, record.checker_version)
        if expect_current_sample
        else None
    )
    with acquire_persistent_lock(_lock_path(target)):
        _guard_source_under_lock(source_path, record.source_hash)
        _guard_sample_under_lock(expected_sample)
        state = load_registry(target)
        _append_recheck(
            state,
            provider_id=record.provider_id,
            existing=state.providers.get(record.provider_id),
            source_hash=record.source_hash,
            stamp=record.checked_at,
        )
        state.providers[record.provider_id] = record
        save_registry(state, target)


def record_check(
    *,
    provider_id: str,
    version: str,
    source_hash: str,
    sample_version: str,
    checker_version: str,
    fingerprint: str,
    status: str,
    capabilities: tuple[DatasetCapability, ...],
    sample_digest: str = "",
    source_path: Path | None = None,
    expect_current_sample: bool = False,
    path: Path | None = None,
    now: dt.datetime | None = None,
    accepted_differences: dict[str, Any] | None = None,
) -> ProviderRecord:
    """Persist a wind-tunnel verdict, with the evidence re-checked under the lock.

    ``source_path`` closes the check/register race: the source is re-hashed while
    the registry transaction lock is held, so a source edit between the tunnel
    run and this write cannot be recorded as evidence for the new bytes.
    ``expect_current_sample`` does the same for the verified sample digest and
    checker version.  ``accepted_differences`` is only written by the explicit
    human acceptance entry, bound to ``fingerprint``.
    """
    record = _build_record(
        provider_id=provider_id,
        version=version,
        source_hash=source_hash,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
        fingerprint=fingerprint,
        status=status,
        capabilities=capabilities,
        source_path=source_path,
        accepted_differences=accepted_differences,
        now=now,
    )
    _persist_record(
        path,
        record,
        source_path=Path(record.source_path) if record.source_path else None,
        expect_current_sample=expect_current_sample,
    )
    return record


def _build_record(
    *,
    provider_id: str,
    version: str,
    source_hash: str,
    sample_version: str,
    sample_digest: str,
    checker_version: str,
    fingerprint: str,
    status: str,
    capabilities: tuple[DatasetCapability, ...],
    source_path: Path | None,
    accepted_differences: dict[str, Any] | None,
    now: dt.datetime | None,
) -> ProviderRecord:
    resolved_source = Path(source_path).expanduser().resolve() if source_path is not None else None
    return ProviderRecord(
        provider_id=provider_id,
        version=version,
        source_hash=source_hash,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
        fingerprint=fingerprint,
        status=status,
        checked_at=(now or dt.datetime.now(dt.UTC)).isoformat(),
        capabilities=capabilities,
        source_path=str(resolved_source) if resolved_source is not None else "",
        accepted_differences=(
            dict(accepted_differences) if accepted_differences is not None else None
        ),
    )


def enable_provider(
    provider_id: str,
    *,
    dataset: DatasetId,
    market: str,
    interval: str | None = None,
    expected_fingerprint: str | None = None,
    path: Path | None = None,
    now: dt.datetime | None = None,
) -> str:
    """Enable one provider for one atomic key; replaces any previous owner."""
    target = path or registry_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    key = enable_key(dataset, market, interval)
    stamp = (now or dt.datetime.now(dt.UTC)).isoformat()
    with acquire_persistent_lock(_lock_path(target)):
        state = load_registry(target)
        record = state.providers.get(provider_id)
        if record is None:
            raise ProviderRegistryError(f"Provider {provider_id} 尚未注册")
        if record.status not in USABLE_STATUSES:
            raise ProviderRegistryError(
                f"Provider {provider_id} 的当前风洞状态为 {record.status}，"
                "只有 PASS 或已接受轻微差异（ACCEPTED）可启用"
            )
        if expected_fingerprint is not None and record.fingerprint != expected_fingerprint:
            raise ProviderRegistryError(
                f"Provider {provider_id} 的注册证据在启用前已变化，请重新 check/register"
            )
        previous = state.enabled.get(key)
        state.enabled[key] = provider_id
        state.enable_history.append(
            {
                "event": "enable",
                "key": key,
                "previous": previous,
                "replaced_by": provider_id,
                "at": stamp,
            }
        )
        save_registry(state, target)
    return key


def enabled_provider(state: RegistryState, key: str) -> ProviderRecord | None:
    provider_id = state.enabled.get(key)
    if provider_id is None:
        return None
    return state.providers.get(provider_id)


def resolve_enabled(
    state: RegistryState, dataset: DatasetId, market: str, interval: str | None = None
) -> ProviderRecord:
    """Return the enabled provider for one market slice or raise."""
    key = enable_key(dataset, market, interval)
    record = enabled_provider(state, key)
    if record is None:
        raise ProviderRegistryError(f"没有为 {key} 启用任何 Provider；请先运行 provider enable")
    return record


def stale_reason(
    record: ProviderRecord,
    *,
    source_hash: str,
    sample_version: str,
    sample_digest: str,
    checker_version: str,
    capabilities: tuple[DatasetCapability, ...],
) -> str | None:
    """Explain why a stored PASS is not the current fingerprint, or ``None``.

    The comparison uses the same canonical fingerprint the wind tunnel wrote, so
    source bytes, the full declared capability set, the sample version and its
    verified content digest, and the checker version all participate. A record
    saved before content digests were persisted cannot be proven current and is
    reported stale instead of being trusted.
    """
    if not record.sample_digest:
        return "注册记录缺少样本内容摘要（旧格式），无法证明当前指纹"
    if not record.fingerprint:
        return "注册记录缺少 Provider 指纹（旧格式），无法证明当前指纹"
    if not record.capabilities:
        return "注册记录缺少已声明能力（旧格式），无法证明当前指纹"
    if record.source_hash != source_hash:
        return "Provider 源码已变化"
    if record.sample_version != sample_version:
        return "样本集版本已变化"
    if record.sample_digest != sample_digest:
        return "同版本样本集内容摘要已变化"
    if record.checker_version != checker_version:
        return "校验器版本已变化"
    if not capabilities:
        return "当前 Provider 未声明任何能力，无法证明当前指纹"
    from quantide.data.datasets.wind_tunnel import provider_fingerprint

    expected = provider_fingerprint(
        source_hash=source_hash,
        capabilities=capabilities,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
    )
    if record.fingerprint != expected:
        return "Provider 声明能力或指纹与当前不一致"
    return None


def stale_record(
    record: ProviderRecord,
    *,
    source_hash: str,
    sample_version: str,
    sample_digest: str,
    checker_version: str,
    capabilities: tuple[DatasetCapability, ...],
) -> bool:
    """Boolean form of :func:`stale_reason` for callers that do not show details."""
    return (
        stale_reason(
            record,
            source_hash=source_hash,
            sample_version=sample_version,
            sample_digest=sample_digest,
            checker_version=checker_version,
            capabilities=capabilities,
        )
        is not None
    )


def describe_registry(state: RegistryState) -> dict[str, Any]:
    """Build the serialisable view used by the CLI and the data-source page."""
    return {
        "providers": [
            {
                **record.as_dict(),
                "stale": False,
            }
            for record in sorted(state.providers.values(), key=lambda item: item.provider_id)
        ],
        "enabled": dict(sorted(state.enabled.items())),
        "enable_history": list(state.enable_history[-20:]),
    }


def provider_request(
    dataset: DatasetId,
    *,
    markets: tuple[str, ...],
    interval: str | None = None,
    start: str | None = None,
    end: str | None = None,
    assets: tuple[str, ...] = (),
) -> DatasetRequest:
    return DatasetRequest(
        dataset=dataset,
        markets=tuple(normalize_market(market) for market in markets),
        assets=assets,
        start=start,
        end=end,
        interval=interval,
    )


def registry_json(state: RegistryState) -> str:
    return json.dumps(state.as_dict(), ensure_ascii=False, indent=2, sort_keys=True)
