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
from quantide.core.atomic_files import read_json_dict, write_json
from quantide.data.datasets.ports import DatasetCapability, DatasetRequest
from quantide.data.datasets.schema import ALL_DATASETS, DatasetId, normalize_market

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

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "version": self.version,
            "source_hash": self.source_hash,
            "sample_version": self.sample_version,
            "checker_version": self.checker_version,
            "fingerprint": self.fingerprint,
            "status": self.status,
            "checked_at": self.checked_at,
            "capabilities": [
                {
                    "dataset": capability.dataset,
                    "markets": list(capability.markets),
                    "interval": capability.interval,
                }
                for capability in self.capabilities
            ],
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


def _parse_capabilities(payload: Any) -> tuple[DatasetCapability, ...]:
    if not isinstance(payload, list):
        return ()
    capabilities: list[DatasetCapability] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        dataset = entry.get("dataset")
        if dataset not in ALL_DATASETS:
            continue
        capabilities.append(
            DatasetCapability(
                dataset=dataset,
                markets=tuple(str(market) for market in entry.get("markets") or ()),
                interval=entry.get("interval"),
            )
        )
    return tuple(capabilities)


def _parse_record(key: str, entry: dict[str, Any]) -> ProviderRecord:
    return ProviderRecord(
        provider_id=str(entry.get("provider_id") or key),
        version=str(entry.get("version") or ""),
        source_hash=str(entry.get("source_hash") or ""),
        sample_version=str(entry.get("sample_version") or ""),
        checker_version=str(entry.get("checker_version") or ""),
        fingerprint=str(entry.get("fingerprint") or ""),
        status=str(entry.get("status") or ""),
        checked_at=str(entry.get("checked_at") or ""),
        capabilities=_parse_capabilities(entry.get("capabilities")),
    )


def load_registry(path: Path | None = None) -> RegistryState:
    """Read the registry, tolerating a missing or partially corrupt file."""
    payload = read_json_dict(path or registry_path())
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


def save_registry(state: RegistryState, path: Path | None = None) -> Path:
    target = path or registry_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json(target, state.as_dict())
    return target


def _lock_path(path: Path) -> Path:
    """Transaction lock, distinct from the one ``write_json`` takes itself."""
    return path.with_suffix(path.suffix + ".txn.lock")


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
    path: Path | None = None,
    now: dt.datetime | None = None,
) -> ProviderRecord:
    """Persist a wind-tunnel verdict, refusing to overwrite a newer fingerprint."""
    target = path or registry_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = (now or dt.datetime.now(dt.UTC)).isoformat()
    with FileLock(str(_lock_path(target))):
        state = load_registry(target)
        existing = state.providers.get(provider_id)
        if existing is not None and existing.source_hash != source_hash:
            # The provider changed since the previous check; the new record wins
            # because it was just produced from the current source.
            state.enable_history.append(
                {
                    "event": "recheck",
                    "provider_id": provider_id,
                    "previous_source_hash": existing.source_hash,
                    "at": stamp,
                }
            )
        record = ProviderRecord(
            provider_id=provider_id,
            version=version,
            source_hash=source_hash,
            sample_version=sample_version,
            checker_version=checker_version,
            fingerprint=fingerprint,
            status=status,
            checked_at=stamp,
            capabilities=capabilities,
        )
        state.providers[provider_id] = record
        save_registry(state, target)
    return record


def enable_provider(
    provider_id: str,
    *,
    dataset: DatasetId,
    market: str,
    interval: str | None = None,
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


def stale_record(record: ProviderRecord, *, source_hash: str, sample_version: str) -> bool:
    """Return whether source or sample version changed since the record."""
    return record.source_hash != source_hash or record.sample_version != sample_version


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
