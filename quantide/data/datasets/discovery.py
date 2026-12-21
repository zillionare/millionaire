"""Provider plugin discovery with structured skip diagnostics.

Discovery reads a declaration by importing the module, so it must only run in a
process that is allowed to execute user code: the CLI, or the controlled child
started by ``provider_runner``. The web process uses the isolated path and only
ever receives executable-free metadata.
"""

from __future__ import annotations

import importlib.util
import sys
import traceback
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from quantide.data.datasets.ports import (
    DatasetCapability,
    ProviderDatasetPorts,
    capability_from_payload,
    capability_payload,
)
from quantide.data.datasets.registry import PROVIDER_ID_PATTERN, provider_dir
from quantide.data.datasets.schema import (
    ALL_DATASETS,
    OPTIONAL_DATASETS,
    REQUIRED_DATASETS,
    DatasetProviderInterface,
    missing_provider_methods,
)


class SkippedProviderReason(StrEnum):
    """Stable reasons a provider file is not usable."""

    SYNTAX_ERROR = "SyntaxError"
    IMPORT_ERROR = "ImportError"
    MISSING_DECLARATION = "MissingProviderDeclaration"
    INVALID_METADATA = "InvalidMetadata"
    DUPLICATE_PROVIDER_ID = "DuplicateProviderId"
    SOURCE_CHECKOUT_REJECTED = "SourceCheckoutRejected"
    FILENAME_MISMATCH = "FilenameMismatch"
    DISCOVERY_FAILED = "DiscoveryFailed"
    INVALID_PROVIDER_INTERFACE = "invalid_provider_interface"


@dataclass(frozen=True)
class SkippedProviderEntry:
    """One rejected file with the reason and a human-readable detail."""

    path: str
    reason: SkippedProviderReason
    detail: str = ""


@dataclass(frozen=True)
class LoadedProvider:
    """A validated provider ready for the wind tunnel."""

    provider_id: str
    display_name: str
    version: str
    path: Path
    source_hash: str
    capabilities: tuple[DatasetCapability, ...]
    provider: DatasetProviderInterface
    env_requirements: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    unavailable_reasons: Mapping[str, str] = field(default_factory=dict)

    def ports(self) -> ProviderDatasetPorts:
        return ProviderDatasetPorts(self.provider, self.capabilities, self.unavailable_reasons)

    def unavailable_reason(self, dataset: str) -> str | None:
        reason = self.unavailable_reasons.get(dataset)
        return str(reason) if reason else None


@dataclass(frozen=True)
class ProviderDiscovery:
    """The outcome of scanning one provider directory."""

    directory: str
    providers: tuple[LoadedProvider, ...] = ()
    skipped: tuple[SkippedProviderEntry, ...] = ()
    by_id: dict[str, LoadedProvider] = field(default_factory=dict)

    def get(self, provider_id: str) -> LoadedProvider | None:
        return self.by_id.get(provider_id)


@dataclass(frozen=True)
class ProviderMetadata:
    """Executable-free provider facts safe to cross a process boundary.

    The web page and any other long-lived caller receive only this shape; the
    ``read`` callable never leaves the isolated worker.
    """

    provider_id: str
    display_name: str
    version: str
    path: str
    source_hash: str
    capabilities: tuple[DatasetCapability, ...]
    env_requirements: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    unavailable_reasons: Mapping[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "version": self.version,
            "path": self.path,
            "source_hash": self.source_hash,
            "capabilities": [capability_dict(item) for item in self.capabilities],
            "env_requirements": list(self.env_requirements),
            "dependencies": list(self.dependencies),
            "allowed_hosts": list(self.allowed_hosts),
            "unavailable_reasons": dict(sorted(self.unavailable_reasons.items())),
        }

    @classmethod
    def from_payload(cls, item: dict[str, Any]) -> ProviderMetadata:
        """Rebuild one metadata record; malformed declarations never become valid."""
        return _metadata_from_payload(item)


@dataclass(frozen=True)
class ProviderMetadataDiscovery:
    """A discovery result that contains no executable provider objects."""

    directory: str
    providers: tuple[ProviderMetadata, ...] = ()
    skipped: tuple[SkippedProviderEntry, ...] = ()

    @classmethod
    def from_discovery(cls, discovery: ProviderDiscovery) -> ProviderMetadataDiscovery:
        return cls(
            directory=discovery.directory,
            providers=tuple(provider_metadata(item) for item in discovery.providers),
            skipped=discovery.skipped,
        )

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ProviderMetadataDiscovery:
        """Rebuild the plain child payload; unknown states never become PASS."""
        return cls(
            directory=str(payload.get("directory") or ""),
            providers=tuple(
                _metadata_from_payload(item) for item in _mappings(payload.get("providers"))
            ),
            skipped=tuple(_skip_from_payload(item) for item in _mappings(payload.get("skipped"))),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "directory": self.directory,
            "providers": [item.as_dict() for item in self.providers],
            "skipped": [
                {"path": item.path, "reason": item.reason.value, "detail": item.detail}
                for item in self.skipped
            ],
        }


def capability_dict(capability: DatasetCapability) -> dict[str, Any]:
    """Serialise a declaration with every fingerprint input.

    The web process may only see this payload, so it must carry the complete
    declaration; a partial payload could not be re-fingerprinted and would let a
    stale PASS look current.
    """
    return capability_payload(capability)


def checkout_rejection(
    directory: str | Path | None, exc: ValueError
) -> tuple[SkippedProviderEntry, ...]:
    """Build the shared "provider dir is inside the checkout" diagnostic."""
    path = str(directory or "")
    return (SkippedProviderEntry(path, SkippedProviderReason.SOURCE_CHECKOUT_REJECTED, str(exc)),)


def _mappings(value: Any) -> list[dict[str, Any]]:
    """Keep only object entries; a malformed payload never becomes a provider."""
    if not isinstance(value, list | tuple):
        return []
    return [item for item in value if isinstance(item, dict)]


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    return tuple(str(item) for item in value)


def _reasons_from_payload(value: Any) -> dict[str, str]:
    """Rebuild optional unavailable reasons; malformed entries are dropped."""
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(reason)
        for key, reason in value.items()
        if str(key) in OPTIONAL_DATASETS and str(reason).strip()
    }


def _metadata_from_payload(item: dict[str, Any]) -> ProviderMetadata:
    return ProviderMetadata(
        provider_id=str(item.get("provider_id") or ""),
        display_name=str(item.get("display_name") or ""),
        version=str(item.get("version") or ""),
        path=str(item.get("path") or ""),
        source_hash=str(item.get("source_hash") or ""),
        capabilities=tuple(
            capability
            for entry in _mappings(item.get("capabilities"))
            if (capability := _capability_from_payload(entry)) is not None
        ),
        env_requirements=_strings(item.get("env_requirements")),
        dependencies=_strings(item.get("dependencies")),
        allowed_hosts=_strings(item.get("allowed_hosts")),
        unavailable_reasons=_reasons_from_payload(item.get("unavailable_reasons")),
    )


def _skip_from_payload(item: dict[str, Any]) -> SkippedProviderEntry:
    try:
        reason = SkippedProviderReason(str(item.get("reason") or ""))
    except ValueError:
        reason = SkippedProviderReason.IMPORT_ERROR
    return SkippedProviderEntry(
        path=str(item.get("path") or ""),
        reason=reason,
        detail=str(item.get("detail") or ""),
    )


def _capability_from_payload(entry: Any) -> DatasetCapability | None:
    return capability_from_payload(entry)


def provider_metadata(provider: LoadedProvider) -> ProviderMetadata:
    return ProviderMetadata(
        provider_id=provider.provider_id,
        display_name=provider.display_name,
        version=provider.version,
        path=str(provider.path),
        source_hash=provider.source_hash,
        capabilities=provider.capabilities,
        env_requirements=provider.env_requirements,
        dependencies=provider.dependencies,
        allowed_hosts=provider.allowed_hosts,
        unavailable_reasons=dict(provider.unavailable_reasons),
    )


def is_provider_file(name: str) -> bool:
    """Return whether a file name is a candidate provider module."""
    return not (name.startswith((".", "_")) or name == "__pycache__")


class ProviderLoadError(Exception):
    def __init__(self, reason: SkippedProviderReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _skip_name(name: str) -> bool:
    return not is_provider_file(name)


def _module_name(provider_id: str, source_hash: str) -> str:
    return f"quantide_provider_{provider_id}_{source_hash[:8]}"


def _load_module(path: Path, provider_id: str, source_hash: str) -> ModuleType:
    module_name = _module_name(provider_id, source_hash)
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ProviderLoadError(SkippedProviderReason.IMPORT_ERROR, "无法创建模块 spec")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except SyntaxError as exc:
        sys.modules.pop(module_name, None)
        raise ProviderLoadError(SkippedProviderReason.SYNTAX_ERROR, str(exc)) from exc
    except Exception as exc:
        sys.modules.pop(module_name, None)
        detail = f"{type(exc).__name__}: {exc}"
        raise ProviderLoadError(SkippedProviderReason.IMPORT_ERROR, detail) from exc
    return module


def _provider_id_of(declaration: Any, path: Path) -> str:
    provider_id = str(getattr(declaration, "provider_id", "") or "")
    if not PROVIDER_ID_PATTERN.match(provider_id):
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA, f"provider_id 非法：{provider_id!r}"
        )
    if path.stem != provider_id:
        raise ProviderLoadError(
            SkippedProviderReason.FILENAME_MISMATCH,
            f"文件名 {path.stem} 与 provider_id {provider_id} 不一致",
        )
    return provider_id


def _check_capability(capability: DatasetCapability) -> None:
    if capability.dataset not in ALL_DATASETS:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA, f"未知数据集 {capability.dataset!r}"
        )
    if not capability.markets:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA, f"{capability.dataset} 未声明 markets"
        )
    if capability.dataset.startswith("bars:") and not capability.interval:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA, f"{capability.dataset} 必须声明 interval"
        )


def _validate_interface(declaration: Any) -> DatasetProviderInterface:
    provider = getattr(declaration, "provider", None)
    if provider is None:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_PROVIDER_INTERFACE,
            "ProviderPlugin.provider 必须提供全部 7 个分数据集接口方法",
        )
    missing = missing_provider_methods(provider)
    if missing:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_PROVIDER_INTERFACE,
            "缺少标准接口方法：" + "、".join(missing),
        )
    return cast(DatasetProviderInterface, provider)


def _validate_reason_entry(name: str, reason: Any, declared: set[str]) -> str:
    if name in REQUIRED_DATASETS:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA,
            f"必需数据集 {name} 不能列入 unavailable_reasons；当前不允许部分接入",
        )
    if name not in OPTIONAL_DATASETS:
        raise ProviderLoadError(SkippedProviderReason.INVALID_METADATA, f"未知可选数据集 {name!r}")
    if name in declared:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA,
            f"{name} 已声明能力却又列入 unavailable_reasons",
        )
    text = str(reason or "").strip()
    if not text:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA,
            f"unavailable_reasons[{name}] 必须填写非空原因",
        )
    return text


def _validate_unavailable_reasons(
    declaration: Any, capabilities: tuple[DatasetCapability, ...]
) -> dict[str, str]:
    raw = getattr(declaration, "unavailable_reasons", None)
    raw = {} if raw is None else raw
    if not isinstance(raw, Mapping):
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA, "unavailable_reasons 必须是映射"
        )
    declared: set[str] = {str(capability.dataset) for capability in capabilities}
    reasons = {
        str(dataset): _validate_reason_entry(str(dataset), reason, declared)
        for dataset, reason in raw.items()
    }
    missing = [name for name in OPTIONAL_DATASETS if name not in declared and name not in reasons]
    if missing:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA,
            f"可选数据集 {'、'.join(missing)} 必须声明能力，或列入 unavailable_reasons 说明原因",
        )
    return reasons


def _validate_core_capabilities(capabilities: tuple[DatasetCapability, ...]) -> None:
    declared = {capability.dataset for capability in capabilities}
    missing = [name for name in REQUIRED_DATASETS if name not in declared]
    if missing:
        raise ProviderLoadError(
            SkippedProviderReason.INVALID_METADATA,
            "缺少必需数据集：" + "、".join(missing) + "；当前不允许部分接入",
        )


def _validate_metadata(
    declaration: Any, path: Path
) -> tuple[str, str, str, tuple[DatasetCapability, ...], Any, Any, Any, Any, dict[str, str]]:
    if declaration is None:
        raise ProviderLoadError(SkippedProviderReason.MISSING_DECLARATION, "缺少 PROVIDER_PLUGIN")
    provider_id = _provider_id_of(declaration, path)
    capabilities = tuple(getattr(declaration, "capabilities", ()) or ())
    if not capabilities:
        raise ProviderLoadError(SkippedProviderReason.INVALID_METADATA, "capabilities 不能为空")
    for capability in capabilities:
        _check_capability(capability)
    _validate_core_capabilities(capabilities)
    reasons = _validate_unavailable_reasons(declaration, capabilities)
    provider = _validate_interface(declaration)
    return (
        provider_id,
        str(getattr(declaration, "display_name", provider_id) or provider_id),
        str(getattr(declaration, "version", "0.0.0") or "0.0.0"),
        capabilities,
        provider,
        tuple(getattr(declaration, "env_requirements", ()) or ()),
        tuple(getattr(declaration, "dependencies", ()) or ()),
        tuple(getattr(declaration, "allowed_hosts", ()) or ()),
        reasons,
    )


def load_provider(path: Path, source_hash: str) -> LoadedProvider:
    """Import one provider file and validate its declaration.

    The provider's private dependency directory (if any) is mounted only for
    the duration of its own module import, so one provider's private package
    can never leak into another provider scanned in the same process.
    """
    from quantide.data.datasets.provider_envs import provider_private_site

    provider_id = path.stem
    with provider_private_site(provider_id):
        module = _load_module(path, provider_id, source_hash)
        declaration = getattr(module, "PROVIDER_PLUGIN", None)
        (
            provider_id,
            display_name,
            version,
            capabilities,
            provider,
            env_requirements,
            dependencies,
            allowed_hosts,
            unavailable_reasons,
        ) = _validate_metadata(declaration, path)
    return LoadedProvider(
        provider_id=provider_id,
        display_name=display_name,
        version=version,
        path=path,
        source_hash=source_hash,
        capabilities=capabilities,
        provider=provider,
        env_requirements=env_requirements,
        dependencies=dependencies,
        allowed_hosts=allowed_hosts,
        unavailable_reasons=unavailable_reasons,
    )


def _source_hash(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_candidate(path: Path) -> tuple[LoadedProvider | None, SkippedProviderEntry | None]:
    try:
        provider = load_provider(path, _source_hash(path))
    except ProviderLoadError as exc:
        return None, SkippedProviderEntry(str(path), exc.reason, exc.detail)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=2)}"
        return None, SkippedProviderEntry(str(path), SkippedProviderReason.IMPORT_ERROR, detail)
    return provider, None


def discover_providers(directory: str | Path | None = None) -> ProviderDiscovery:
    """Scan one flat directory, returning valid providers and skip diagnostics."""
    try:
        root = provider_dir(directory)
    except ValueError as exc:
        return ProviderDiscovery(
            str(directory or ""),
            skipped=checkout_rejection(directory, exc),
        )
    if not root.is_dir():
        return ProviderDiscovery(str(root))
    providers: list[LoadedProvider] = []
    skipped: list[SkippedProviderEntry] = []
    seen: set[str] = set()
    for path in sorted(root.glob("*.py")):
        if _skip_name(path.name):
            continue
        provider, skip = _load_candidate(path)
        if skip is not None:
            skipped.append(skip)
            continue
        assert provider is not None
        if provider.provider_id in seen:
            skipped.append(
                SkippedProviderEntry(
                    str(path),
                    SkippedProviderReason.DUPLICATE_PROVIDER_ID,
                    f"{provider.provider_id} 已由另一个文件声明",
                )
            )
            continue
        seen.add(provider.provider_id)
        providers.append(provider)
    return ProviderDiscovery(
        str(root),
        tuple(providers),
        tuple(skipped),
        {provider.provider_id: provider for provider in providers},
    )
