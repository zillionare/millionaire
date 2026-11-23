"""Provider plugin discovery with structured skip diagnostics.

Discovery never executes provider code in the web process: it imports the
module only to read the declaration, and all data reads go through the
isolated runner in ``service``.
"""

from __future__ import annotations

import importlib.util
import sys
import traceback
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import ModuleType
from typing import Any

from quantide.data.datasets.ports import DatasetCapability, ProviderDatasetPorts, ReadFn
from quantide.data.datasets.registry import PROVIDER_ID_PATTERN, provider_dir
from quantide.data.datasets.schema import ALL_DATASETS


class SkippedProviderReason(StrEnum):
    """Stable reasons a provider file is not usable."""

    SYNTAX_ERROR = "SyntaxError"
    IMPORT_ERROR = "ImportError"
    MISSING_DECLARATION = "MissingProviderDeclaration"
    INVALID_METADATA = "InvalidMetadata"
    DUPLICATE_PROVIDER_ID = "DuplicateProviderId"
    SOURCE_CHECKOUT_REJECTED = "SourceCheckoutRejected"
    FILENAME_MISMATCH = "FilenameMismatch"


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
    read: ReadFn
    env_requirements: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()

    def ports(self) -> ProviderDatasetPorts:
        return ProviderDatasetPorts(self.read, self.capabilities)


@dataclass(frozen=True)
class ProviderDiscovery:
    """The outcome of scanning one provider directory."""

    directory: str
    providers: tuple[LoadedProvider, ...] = ()
    skipped: tuple[SkippedProviderEntry, ...] = ()
    by_id: dict[str, LoadedProvider] = field(default_factory=dict)

    def get(self, provider_id: str) -> LoadedProvider | None:
        return self.by_id.get(provider_id)


class ProviderLoadError(Exception):
    def __init__(self, reason: SkippedProviderReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _skip_name(name: str) -> bool:
    return name.startswith((".", "_")) or name == "__pycache__"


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


def _validate_metadata(declaration: Any, path: Path) -> tuple[str, str, str, Any, Any, Any, Any]:
    if declaration is None:
        raise ProviderLoadError(SkippedProviderReason.MISSING_DECLARATION, "缺少 PROVIDER_PLUGIN")
    provider_id = _provider_id_of(declaration, path)
    capabilities = tuple(getattr(declaration, "capabilities", ()) or ())
    if not capabilities:
        raise ProviderLoadError(SkippedProviderReason.INVALID_METADATA, "capabilities 不能为空")
    for capability in capabilities:
        _check_capability(capability)
    read = getattr(declaration, "read", None)
    if not callable(read):
        raise ProviderLoadError(SkippedProviderReason.INVALID_METADATA, "read 必须可调用")
    return (
        provider_id,
        str(getattr(declaration, "display_name", provider_id) or provider_id),
        str(getattr(declaration, "version", "0.0.0") or "0.0.0"),
        capabilities,
        read,
        tuple(getattr(declaration, "env_requirements", ()) or ()),
        tuple(getattr(declaration, "allowed_hosts", ()) or ()),
    )


def load_provider(path: Path, source_hash: str) -> LoadedProvider:
    """Import one provider file and validate its declaration."""
    provider_id = path.stem
    module = _load_module(path, provider_id, source_hash)
    declaration = getattr(module, "PROVIDER_PLUGIN", None)
    (
        provider_id,
        display_name,
        version,
        capabilities,
        read,
        env_requirements,
        allowed_hosts,
    ) = _validate_metadata(declaration, path)
    return LoadedProvider(
        provider_id=provider_id,
        display_name=display_name,
        version=version,
        path=path,
        source_hash=source_hash,
        capabilities=capabilities,
        read=read,
        env_requirements=env_requirements,
        allowed_hosts=allowed_hosts,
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
            skipped=(
                SkippedProviderEntry(
                    str(directory or ""),
                    SkippedProviderReason.SOURCE_CHECKOUT_REJECTED,
                    str(exc),
                ),
            ),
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
