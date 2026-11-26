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

from filelock import FileLock

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_config_dir
from quantide.core.atomic_files import write_json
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


class ProviderRegistryError(ValueError):
    """The registry file or an enable request is inconsistent."""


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

    def as_dict(self) -> dict[str, Any]:
        return {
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


def _parse_capabilities(payload: Any) -> tuple[DatasetCapability, ...]:
    if not isinstance(payload, list):
        return ()
    capabilities: list[DatasetCapability] = []
    for entry in payload:
        capability = capability_from_payload(entry)
        if capability is not None:
            capabilities.append(capability)
    return tuple(capabilities)


def _parse_record(key: str, entry: dict[str, Any]) -> ProviderRecord:
    return ProviderRecord(
        provider_id=str(entry.get("provider_id") or key),
        version=str(entry.get("version") or ""),
        source_hash=str(entry.get("source_hash") or ""),
        sample_version=str(entry.get("sample_version") or ""),
        sample_digest=str(entry.get("sample_digest") or ""),
        checker_version=str(entry.get("checker_version") or ""),
        fingerprint=str(entry.get("fingerprint") or ""),
        status=str(entry.get("status") or ""),
        checked_at=str(entry.get("checked_at") or ""),
        capabilities=_parse_capabilities(entry.get("capabilities")),
    )


def load_registry(path: Path | None = None) -> RegistryState:
    """Read the registry, distinguishing a missing file from a corrupt one (R-13).

    A missing file is a fresh install (empty state).  A file that exists but
    cannot be parsed raises :class:`ProviderRegistryError` rather than silently
    returning ``{}``: otherwise every enabled provider disappears and readiness
    falls back to "the built-in source can serve it", which is exactly the wrong
    conclusion for a corrupt registry.
    """
    target = path or registry_path()
    payload = _read_registry_payload(target)
    state = RegistryState()
    providers = payload.get("providers")
    if isinstance(providers, dict):
        for key, entry in providers.items():
            if isinstance(entry, dict):
                state.providers[key] = _parse_record(key, entry)
    enabled = payload.get("enabled")
    if isinstance(enabled, dict):
        state.enabled = {str(key): str(value) for key, value in enabled.items()}
    history = payload.get("enable_history")
    if isinstance(history, list):
        state.enable_history = [entry for entry in history if isinstance(entry, dict)]
    return state


def _read_registry_payload(target: Path) -> dict[str, Any]:
    """Return the parsed registry object, or raise on a corrupt existing file."""
    if not target.exists():
        return {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProviderRegistryError(f"注册表文件损坏，无法解析：{target}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise ProviderRegistryError(f"注册表文件不是 JSON 对象：{target}")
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
    with FileLock(str(_lock_path(target))):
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
) -> ProviderRecord:
    """Persist a wind-tunnel verdict, with the evidence re-checked under the lock.

    ``source_path`` closes the check/register race: the source is re-hashed while
    the registry transaction lock is held, so a source edit between the tunnel
    run and this write cannot be recorded as evidence for the new bytes.
    ``expect_current_sample`` does the same for the verified sample digest and
    checker version.
    """
    stamp = (now or dt.datetime.now(dt.UTC)).isoformat()
    record = ProviderRecord(
        provider_id=provider_id,
        version=version,
        source_hash=source_hash,
        sample_version=sample_version,
        sample_digest=sample_digest,
        checker_version=checker_version,
        fingerprint=fingerprint,
        status=status,
        checked_at=stamp,
        capabilities=capabilities,
    )
    _persist_record(
        path,
        record,
        source_path=source_path,
        expect_current_sample=expect_current_sample,
    )
    return record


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
    with FileLock(str(_lock_path(target))):
        state = load_registry(target)
        record = state.providers.get(provider_id)
        if record is None:
            raise ProviderRegistryError(f"Provider {provider_id} 尚未注册")
        if record.status != "PASS":
            raise ProviderRegistryError(
                f"Provider {provider_id} 的当前风洞状态为 {record.status}，只有 PASS 可启用"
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
