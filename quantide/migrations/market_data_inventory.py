"""Read-only market-data inventory plan for an explicit ``include-data`` slice.

This module plans, but never copies, the known durable market-data layout of an
already validated paired v1 profile. It is only consulted when the caller
explicitly opts in; the default profile inventory still excludes ``data/``.

The layout comes from the frozen :data:`quantide.migrations.manifests.DATA_STORES`
declarations. Each declared store is resolved from the real ``data_home`` and
classified as present, missing, duplicate or unresolved. Content that is not a
declared store is reported as unresolved rather than assumed disposable; known
runtime locks are excluded, and session secrets plus the local Agent target
registration are excluded without ever being opened.

A store that is a symlink, a special file, unreadable, or overlaps a core/user
profile asset is refused as unresolved instead of being followed or
double-counted. Regular market files are hashed from their actual bytes; no
secret or registration file is read. Caller-facing summaries contain only
roles, backup-relative paths, states and reason codes, never absolute source
paths, contents or secrets. ``complete_backup`` and ``restore_ready`` remain
false: this is a plan, not a backup.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from quantide.migrations.backup_inventory import (
    _KNOWN_SECRET_NAMES,
    CATEGORY_EXCLUDED,
    CATEGORY_UNRESOLVED,
    CONFIG_EXCLUSIONS,
    CONFIG_FACT_DIRS,
    CONFIG_FACT_FILES,
    CONFIG_REGISTRATIONS,
    REASON_LOCAL_TARGET_REGISTRY,
    REASON_LOCK,
    REASON_NOT_DIRECTORY,
    REASON_NOT_REGULAR_FILE,
    REASON_POSSIBLE_SIDECAR,
    REASON_SECRET,
    REASON_SYMLINK,
    REASON_UNREADABLE,
    REASON_UNRECOGNIZED,
    InventoryFile,
    InventoryItem,
    _empty_directory_count,
    _entry_kind,
    _hash_regular_file,
    _is_sidecar_name,
    _tree_relative,
)
from quantide.migrations.initialize import DATA_MANIFEST_NAME
from quantide.migrations.manifests import DATA_STORES, ManifestStore
from quantide.migrations.profile_backup import _Source

MARKET_INVENTORY_VERSION = 1
MARKET_INVENTORY_SCOPE = "market_data_inventory"
MARKET_DATA_DIRECTORY = "data"

STORE_PRESENT = "present"
STORE_MISSING = "missing"
STORE_DUPLICATE = "duplicate"
STORE_UNRESOLVED = "unresolved"

REASON_OVERLAPS_PROFILE_ASSET = "overlaps_profile_asset"

type _Claim = Callable[[Path, str, str], bool]
type _Exclude = Callable[[str, str, str, str], None]

_STRUCTURE_ROOT = PurePosixPath(MARKET_DATA_DIRECTORY)
_MARKET_LOCK_SUFFIX = ".lock"
_MARKET_LOCK_PATHS = frozenset(f"{store.path}{_MARKET_LOCK_SUFFIX}" for store in DATA_STORES)
_KNOWN_LOCK_NAMES = frozenset(
    {
        *(name for name, (_role, reason) in CONFIG_EXCLUSIONS.items() if reason == REASON_LOCK),
        "quantide.initialize.lock",
        ".quantide.pid.lock",
        ".session-key.lock",
    }
)


@dataclass(frozen=True)
class MarketStoreStatus:
    """Public classification of one declared durable market store."""

    kind: str
    path: str
    state: str


@dataclass(frozen=True)
class MarketScanResult:
    """Controlled result the profile inventory merges into its own plan."""

    items: tuple[InventoryItem, ...]
    stores: tuple[MarketStoreStatus, ...]
    deduplicated: tuple[str, ...]


@dataclass
class _MarketScan:
    """Mutable accumulator shared by the market-data scan helpers."""

    stores: dict[str, ManifestStore]
    states: dict[str, str]
    items: list[InventoryItem]
    deduplicated: list[str]
    protected: tuple[tuple[Path, str], ...]
    claim: _Claim
    exclude: _Exclude


def scan_market_data(
    source: _Source,
    persisted: dict[str, str],
    *,
    claim: _Claim,
    exclude: _Exclude,
) -> MarketScanResult:
    """Enumerate the known durable market layout from one paired profile.

    ``claim`` and ``exclude`` are the profile inventory's own callbacks, so the
    market slice shares its deduplication set and exclusion ordering. Absolute
    source paths stay on the returned items and never enter the summary.
    """
    stores = {store.path: store for store in DATA_STORES}
    scan = _MarketScan(
        stores=stores,
        states={path: STORE_MISSING for path in stores},
        items=[],
        deduplicated=[],
        protected=_protected_profile_assets(source, persisted),
        claim=claim,
        exclude=exclude,
    )

    root = source.data_root / MARKET_DATA_DIRECTORY
    kind, _info = _entry_kind(root)
    if kind == "missing":
        return _result(scan)
    if kind == "symlink":
        exclude("market_data", REASON_SYMLINK, CATEGORY_UNRESOLVED, MARKET_DATA_DIRECTORY)
        _mark_all(scan.states, STORE_UNRESOLVED)
        return _result(scan)
    if kind != "directory":
        exclude(
            "market_data",
            REASON_NOT_DIRECTORY,
            CATEGORY_UNRESOLVED,
            MARKET_DATA_DIRECTORY,
        )
        _mark_all(scan.states, STORE_UNRESOLVED)
        return _result(scan)

    if source.config_root != source.data_root:
        _scan_data_root(source, exclude, scan.deduplicated)
    else:
        scan.deduplicated.extend(_same_directory_dedup(source))

    _walk_data_tree(scan, root, _STRUCTURE_ROOT)
    return _result(scan)


def _result(scan: _MarketScan) -> MarketScanResult:
    scan.items.sort(key=lambda item: (item.relative_path, item.role))
    statuses = tuple(
        MarketStoreStatus(store.kind, store.path, scan.states[store.path]) for store in DATA_STORES
    )
    return MarketScanResult(tuple(scan.items), statuses, tuple(scan.deduplicated))


def _mark_all(states: dict[str, str], value: str) -> None:
    for path in states:
        states[path] = value


def _mark_subtree(states: dict[str, str], relative: PurePosixPath, value: str) -> None:
    for path in states:
        if PurePosixPath(path).is_relative_to(relative):
            states[path] = value


def _structural_directories() -> frozenset[PurePosixPath]:
    """Directories that only exist to hold declared stores."""
    structural: set[PurePosixPath] = set()
    for store in DATA_STORES:
        for parent in PurePosixPath(store.path).parents:
            if parent in {_STRUCTURE_ROOT, PurePosixPath(".")}:
                continue
            if parent.is_relative_to(_STRUCTURE_ROOT):
                structural.add(parent)
    return frozenset(structural)


def _walk_data_tree(scan: _MarketScan, directory: Path, relative: PurePosixPath) -> None:
    structural = _structural_directories()
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        scan.exclude("market_data", REASON_UNREADABLE, CATEGORY_UNRESOLVED, str(relative))
        _mark_subtree(scan.states, relative, STORE_UNRESOLVED)
        return
    for entry in entries:
        child = relative / entry.name
        child_text = str(child)
        kind, _info = _entry_kind(entry)
        if child_text in scan.stores:
            _classify_store(scan, entry, scan.stores[child_text])
        elif child in structural:
            _walk_structural(scan, entry, child, kind)
        elif _classify_known_non_market(entry, child_text, kind, scan.exclude):
            continue
        elif _is_sidecar_name(entry.name):
            scan.exclude(
                "market_data_unknown",
                REASON_POSSIBLE_SIDECAR,
                CATEGORY_UNRESOLVED,
                child_text,
            )
        else:
            _classify_unknown(child_text, kind, scan.exclude)


def _walk_structural(scan: _MarketScan, entry: Path, child: PurePosixPath, kind: str) -> None:
    if kind == "symlink":
        scan.exclude("market_data", REASON_SYMLINK, CATEGORY_UNRESOLVED, str(child))
        _mark_subtree(scan.states, child, STORE_UNRESOLVED)
        return
    if kind != "directory":
        scan.exclude("market_data", REASON_NOT_DIRECTORY, CATEGORY_UNRESOLVED, str(child))
        _mark_subtree(scan.states, child, STORE_UNRESOLVED)
        return
    _walk_data_tree(scan, entry, child)


def _classify_store(scan: _MarketScan, entry: Path, store: ManifestStore) -> None:
    states = scan.states
    kind, _info = _entry_kind(entry)
    if kind == "missing":
        states[store.path] = STORE_MISSING
        return
    if kind == "symlink":
        scan.exclude(store.kind, REASON_SYMLINK, CATEGORY_UNRESOLVED, store.path)
        states[store.path] = STORE_UNRESOLVED
        return
    if kind == "unreadable":
        scan.exclude(store.kind, REASON_UNREADABLE, CATEGORY_UNRESOLVED, store.path)
        states[store.path] = STORE_UNRESOLVED
        return
    expected_file = store.path.endswith(".parquet")
    if expected_file and kind != "regular":
        scan.exclude(store.kind, REASON_NOT_REGULAR_FILE, CATEGORY_UNRESOLVED, store.path)
        states[store.path] = STORE_UNRESOLVED
        return
    if not expected_file and kind != "directory":
        scan.exclude(store.kind, REASON_NOT_DIRECTORY, CATEGORY_UNRESOLVED, store.path)
        states[store.path] = STORE_UNRESOLVED
        return
    if _profile_overlap(entry, scan.protected):
        scan.exclude(
            store.kind,
            REASON_OVERLAPS_PROFILE_ASSET,
            CATEGORY_UNRESOLVED,
            store.path,
        )
        states[store.path] = STORE_UNRESOLVED
        return
    if not scan.claim(entry, store.kind, store.path):
        states[store.path] = STORE_DUPLICATE
        return
    if expected_file:
        _add_market_file(scan, entry, store)
        return
    files, empty_directories = _scan_store_tree(store, entry, scan.exclude)
    scan.items.append(
        InventoryItem(
            role=store.kind,
            relative_path=store.path,
            kind="tree",
            files=tuple(files),
            empty_directories=empty_directories,
        )
    )
    states[store.path] = STORE_PRESENT


def _add_market_file(scan: _MarketScan, entry: Path, store: ManifestStore) -> None:
    hashed = _hash_regular_file(entry)
    if hashed is None:
        scan.exclude(store.kind, REASON_UNREADABLE, CATEGORY_UNRESOLVED, store.path)
        scan.states[store.path] = STORE_UNRESOLVED
        return
    size, digest, device, inode, mtime_ns = hashed
    scan.items.append(
        InventoryItem(
            role=store.kind,
            relative_path=store.path,
            kind="file",
            files=(
                InventoryFile(
                    store.kind,
                    store.path,
                    entry,
                    size,
                    digest,
                    device,
                    inode,
                    mtime_ns,
                ),
            ),
        )
    )
    scan.states[store.path] = STORE_PRESENT


def _scan_store_tree(
    store: ManifestStore,
    root: Path,
    exclude: _Exclude,
) -> tuple[list[InventoryFile], int]:
    files: list[InventoryFile] = []
    visited: list[Path] = []

    def on_error(error: OSError) -> None:
        name = getattr(error, "filename", None)
        relative = (
            _tree_relative(store.path, root, Path(os.fsdecode(name)))
            if name is not None
            else store.path
        )
        exclude(store.kind, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)

    for directory, dirnames, filenames in os.walk(root, followlinks=False, onerror=on_error):
        dirnames.sort()
        filenames.sort()
        visited.append(Path(directory))
        _prune_links(store, root, directory, dirnames, exclude)
        for name in filenames:
            candidate = Path(directory) / name
            relative = _tree_relative(store.path, root, candidate)
            _classify_tree_file(store, candidate, relative, files, exclude)
    return files, _empty_directory_count(root, visited, files)


def _prune_links(
    store: ManifestStore,
    root: Path,
    directory: str,
    dirnames: list[str],
    exclude: _Exclude,
) -> None:
    for name in list(dirnames):
        candidate = Path(directory) / name
        if candidate.is_symlink():
            dirnames.remove(name)
            exclude(
                store.kind,
                REASON_SYMLINK,
                CATEGORY_UNRESOLVED,
                _tree_relative(store.path, root, candidate),
            )


def _classify_tree_file(
    store: ManifestStore,
    candidate: Path,
    relative: str,
    files: list[InventoryFile],
    exclude: _Exclude,
) -> None:
    kind, _info = _entry_kind(candidate)
    if kind == "symlink":
        exclude(store.kind, REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
        return
    if kind != "regular":
        reason = REASON_UNREADABLE if kind in {"unreadable", "missing"} else REASON_NOT_REGULAR_FILE
        exclude(store.kind, reason, CATEGORY_UNRESOLVED, relative)
        return
    if candidate.name in _KNOWN_SECRET_NAMES:
        exclude(store.kind, REASON_SECRET, CATEGORY_EXCLUDED, relative)
        return
    if candidate.name in CONFIG_REGISTRATIONS:
        exclude(
            store.kind,
            REASON_LOCAL_TARGET_REGISTRY,
            CATEGORY_EXCLUDED,
            relative,
        )
        return
    if _is_sidecar_name(candidate.name):
        exclude(store.kind, REASON_POSSIBLE_SIDECAR, CATEGORY_UNRESOLVED, relative)
        return
    hashed = _hash_regular_file(candidate)
    if hashed is None:
        exclude(store.kind, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)
        return
    size, digest, device, inode, mtime_ns = hashed
    files.append(
        InventoryFile(
            store.kind,
            relative,
            candidate,
            size,
            digest,
            device,
            inode,
            mtime_ns,
        )
    )


def _same_directory_dedup(source: _Source) -> tuple[str, ...]:
    """Report core and local user assets already covered by the profile plan.

    In a same-directory profile the market root is ``config/data``. The core
    files and default workspaces live beside it, so the market scan never
    enumerates or claims them again.
    """
    candidates = (
        ("config/quantide.db", source.database),
        ("config/config_manifest.json", source.config_manifest),
        ("data_manifest.json", source.data_manifest),
        ("config/factors", source.config_root / "factors"),
        ("config/strategies", source.config_root / "strategies"),
    )
    deduplicated: list[str] = []
    for relative, path in candidates:
        kind, _info = _entry_kind(path)
        if kind != "missing":
            deduplicated.append(relative)
    return tuple(deduplicated)


def _scan_data_root(source: _Source, exclude: _Exclude, deduplicated: list[str]) -> None:
    """Classify content next to a separate data home's ``data/`` directory."""
    try:
        entries = sorted(source.data_root.iterdir(), key=lambda item: item.name)
    except OSError:
        exclude("market_data", REASON_UNREADABLE, CATEGORY_UNRESOLVED, "data_home")
        return
    for entry in entries:
        name = entry.name
        if name == MARKET_DATA_DIRECTORY:
            continue
        if name == DATA_MANIFEST_NAME:
            deduplicated.append(name)
            continue
        kind, _info = _entry_kind(entry)
        if _classify_known_non_market(entry, name, kind, exclude):
            continue
        _classify_unknown(name, kind, exclude)


def _classify_known_non_market(entry: Path, relative: str, kind: str, exclude: _Exclude) -> bool:
    name = entry.name
    if name in _KNOWN_SECRET_NAMES:
        _exclude_known(entry, relative, "session_key", REASON_SECRET, kind, exclude)
        return True
    if name in CONFIG_REGISTRATIONS:
        _exclude_known(
            entry,
            relative,
            "skill_targets",
            REASON_LOCAL_TARGET_REGISTRY,
            kind,
            exclude,
        )
        return True
    if name in _KNOWN_LOCK_NAMES or relative in _MARKET_LOCK_PATHS:
        _exclude_known(entry, relative, "lock_file", REASON_LOCK, kind, exclude)
        return True
    return False


def _exclude_known(
    entry: Path,
    relative: str,
    role: str,
    reason: str,
    kind: str,
    exclude: _Exclude,
) -> None:
    if kind == "regular":
        exclude(role, reason, CATEGORY_EXCLUDED, relative)
        return
    if kind == "symlink":
        exclude(role, REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
    elif kind == "unreadable":
        exclude(role, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)
    else:
        exclude(role, REASON_NOT_REGULAR_FILE, CATEGORY_UNRESOLVED, relative)


def _classify_unknown(relative: str, kind: str, exclude: _Exclude) -> None:
    if kind == "symlink":
        exclude("market_data_unknown", REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
    elif kind == "regular":
        exclude(
            "market_data_unknown",
            REASON_UNRECOGNIZED,
            CATEGORY_UNRESOLVED,
            relative,
        )
    elif kind == "unreadable":
        exclude(
            "market_data_unknown",
            REASON_UNREADABLE,
            CATEGORY_UNRESOLVED,
            relative,
        )
    else:
        exclude(
            "market_data_unknown",
            REASON_NOT_REGULAR_FILE,
            CATEGORY_UNRESOLVED,
            relative,
        )


def _protected_profile_assets(
    source: _Source, persisted: dict[str, str]
) -> tuple[tuple[Path, str], ...]:
    assets: list[tuple[Path, str]] = [
        (source.database, "database"),
        (source.config_manifest, "config_manifest"),
        (source.data_manifest, "data_manifest"),
    ]
    for name, (role, _relative) in CONFIG_FACT_DIRS.items():
        assets.append((source.config_root / name, role))
    for name, (role, _relative) in CONFIG_FACT_FILES.items():
        assets.append((source.config_root / name, role))
    for field, name, role in (
        ("factor_dir", "factors", "user_factors"),
        ("strategy_dir", "strategies", "user_strategies"),
    ):
        assets.append((source.config_root / name, role))
        raw = persisted.get(field, "").strip()
        if not raw:
            continue
        try:
            candidate = Path(raw).expanduser()
        except (RuntimeError, ValueError, OSError):
            continue
        if candidate.is_absolute():
            assets.append((candidate, role))
    return tuple(assets)


def _profile_overlap(entry: Path, protected: tuple[tuple[Path, str], ...]) -> bool:
    try:
        candidate = entry.absolute()
        candidate_resolved = entry.resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    for path, _role in protected:
        try:
            other = path.absolute()
            other_resolved = path.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if candidate == other or candidate_resolved == other_resolved:
            return True
        if candidate.is_relative_to(other) or other.is_relative_to(candidate):
            return True
        if candidate_resolved.is_relative_to(other_resolved) or other_resolved.is_relative_to(
            candidate_resolved
        ):
            return True
    return False


__all__ = [
    "MARKET_INVENTORY_SCOPE",
    "MARKET_INVENTORY_VERSION",
    "MarketScanResult",
    "MarketStoreStatus",
    "scan_market_data",
]
