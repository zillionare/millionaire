"""Read-only file inventory plan for a future complete backup.

This slice does **not** copy anything. Given an explicit, stopped, paired v1
profile it produces a deterministic, de-duplicated plan of the durable files a
later complete backup would need, together with explicit exclusions and
unresolved content. It never writes, deletes, checkpoints or repairs a source.

The plan is built from the profile itself, not from the running process:

- the SQLite database and both v1 manifests are core facts;
- the persisted ``app_state.factor_dir`` and ``app_state.strategy_dir`` are read
  read-only from this profile, so an empty value uses this profile's own
  ``factors``/``strategies`` directory and never another profile's settings,
  environment or default home;
- known config-home facts (extensions, providers, models, reports, runtimes,
  intents) are included when present;
- logs, rebuildable caches, locks, session secrets and SQLite sidecars are
  excluded only where the profile gives evidence; unknown names are reported as
  unresolved instead of being assumed disposable;
- the full market-data home is annotated as not included by default;
- anything unrecognised, non-regular (FIFO/socket/device), unreadable,
  symlinked, nested or overlapping a profile root is reported as unresolved
  instead of being silently treated as covered.

The final source re-check only covers the three core files. The non-core
inventory is a read-only observation of the stopped profile; it makes no claim
to provide the consistency guarantees a future write phase would need.

``complete_backup`` and ``restore_ready`` are always false: this is a plan, not
a backup. Caller-facing summaries contain only controlled roles, backup-relative
paths and reason codes; absolute source paths stay on the internal plan object.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import StorageState, open_read_only_database
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
)
from quantide.migrations.profile_backup import (
    ProfileBackupError,
    _prepare_source,
    _require_source_unchanged,
    _Source,
)

if TYPE_CHECKING:
    from quantide.migrations.market_data_inventory import MarketStoreStatus

INVENTORY_VERSION = 1
INVENTORY_SCOPE = "profile_inventory"

CATEGORY_FACT = "fact"
CATEGORY_EXCLUDED = "excluded"
CATEGORY_UNRESOLVED = "unresolved"
CATEGORY_DUPLICATE = "duplicate"

REASON_LOGS = "logs"
REASON_REBUILDABLE_CACHE = "rebuildable_cache"
REASON_LOCK = "lock"
REASON_SECRET = "secret"
REASON_POSSIBLE_SIDECAR = "possible_sqlite_sidecar"
REASON_EPHEMERAL = "ephemeral_state"
REASON_MARKET_DATA = "default_excluded_market_data"
REASON_UNRECOGNIZED = "unrecognized_content"
REASON_SYMLINK = "symlink"
REASON_UNREADABLE = "unreadable"
REASON_NOT_REGULAR_FILE = "not_a_regular_file"
REASON_UNSAFE = "unsafe_path"
REASON_RELATIVE = "relative_configured_path"
REASON_OVERLAP = "overlaps_profile_root"
REASON_NOT_DIRECTORY = "not_a_directory"
REASON_MISSING = "missing_configured_directory"
REASON_UNREACHABLE_PREFIX = "unreachable_prefix"
REASON_DUPLICATE = "duplicate_source"
REASON_NESTED_WORKSPACE = "nested_workspace"
REASON_LOCAL_TARGET_REGISTRY = "local_target_registry"

CORE = {
    DATABASE_FILE_NAME: ("database", "config/quantide.db"),
    CONFIG_MANIFEST_NAME: ("config_manifest", "config/config_manifest.json"),
    DATA_MANIFEST_NAME: ("data_manifest", DATA_MANIFEST_NAME),
}

CONFIG_FACT_DIRS = {
    "extensions": ("user_extensions", "config/extensions"),
    "models": ("model_metadata", "config/models"),
    "backtest_logs": ("backtest_logs", "config/backtest_logs"),
    "providers": ("provider_registry", "config/providers"),
    "audit-reports": ("audit_reports", "config/audit-reports"),
    "factor-tracking": ("factor_tracking", "config/factor-tracking"),
}

CONFIG_FACT_FILES = {
    "consistency_report.json": ("consistency_report", "config/consistency_report.json"),
    "wind-tunnel-records.json": (
        "factor_wind_tunnel_records",
        "config/wind-tunnel-records.json",
    ),
    "backtest-audit-bindings.json": (
        "backtest_audit_bindings",
        "config/backtest-audit-bindings.json",
    ),
    "strategy_runtimes.json": ("strategy_runtimes", "config/strategy_runtimes.json"),
    "monthly-intents.json": ("monthly_intents", "config/monthly-intents.json"),
}

# Exact, profile-owned artifacts. Only these names are excluded by evidence.
CONFIG_EXCLUSIONS = {
    "logs": ("logs", REASON_LOGS),
    "samples": ("installed_samples", REASON_REBUILDABLE_CACHE),
    "market-snapshots": ("market_snapshots", REASON_REBUILDABLE_CACHE),
    "baostock-budget.json": ("baostock_budget", REASON_EPHEMERAL),
    ".quantide.pid": ("pid_file", REASON_LOCK),
    ".quantide.pid.lock": ("instance_lock", REASON_LOCK),
    "quantide.migrate.lock": ("migration_lock", REASON_LOCK),
    ".session-key": ("session_key", REASON_SECRET),
    ".session-key.lock": ("session_key_lock", REASON_LOCK),
    "quantide.initialize.lock": ("profile_lock", REASON_LOCK),
}

# Exact config-home registrations written by ``skill install``. They record the
# host-local Agent export roots, so they are excluded only as an opaque regular
# file: its contents are never read or traversed, and a directory/link/special
# file of the same name is a controlled unresolved entry instead of being
# silently treated as covered.
CONFIG_REGISTRATIONS = {
    "skill-targets.json": ("skill_targets", REASON_LOCAL_TARGET_REGISTRY),
}

WORKSPACES = (
    ("factor_dir", "factors", "user_factors", "config/factors", "user-files/factors"),
    (
        "strategy_dir",
        "strategies",
        "user_strategies",
        "config/strategies",
        "user-files/strategies",
    ),
)

# Inspecting a name-like sidecar is allowed, but it must not be claimed covered
# and must not be dropped: the file may be a live SQLite sidecar.
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
# Exact known app credential filename; never read or hash it.
_KNOWN_SECRET_NAMES = frozenset({".session-key"})
# Privileged platform aliases (e.g. macOS /tmp, /var). Only these exact
# root-level paths may be symlinks; anything below them is user-controlled.
_SYSTEM_ALIAS_ROOTS = frozenset({"/tmp", "/var", "/etc", "/home"} if os.name != "nt" else ())

_HASH_CHUNK = 1024 * 1024

_MISSING = "missing"
_SYMLINK = "symlink"
_DIRECTORY = "directory"
_REGULAR = "regular"
_OTHER = "other"
_UNREADABLE = "unreadable"


class InventoryError(StorageGateError):
    """A read-only backup inventory plan was refused."""


@dataclass(frozen=True)
class InventoryFile:
    """One concrete file that a later copy would preserve."""

    role: str
    path: str
    source: Path
    bytes: int
    sha256: str
    device: int = 0
    inode: int = 0
    mtime_ns: int = 0


@dataclass(frozen=True)
class InventoryItem:
    """One planned backup-relative file or directory tree."""

    role: str
    relative_path: str
    kind: str
    files: tuple[InventoryFile, ...] = ()
    empty_directories: int = 0

    @property
    def bytes(self) -> int:
        return sum(item.bytes for item in self.files)


@dataclass(frozen=True)
class InventoryExclusion:
    """A source intentionally excluded or not safely coverable."""

    role: str
    reason: str
    category: str
    relative_path: str


#: Controlled per-workspace layout facts derived from the checked source plan.
#: ``implicit`` = empty stored value (profile default root); ``local`` = explicit
#: value equal to the profile default root; ``external`` = explicit external root
#: that owns the active files; ``shared`` = a later workspace whose external root
#: was already claimed by the factor workspace.
WORKSPACE_IMPLICIT = "implicit"
WORKSPACE_LOCAL = "local"
WORKSPACE_EXTERNAL = "external"
WORKSPACE_SHARED = "shared"
WORKSPACE_KINDS = frozenset(
    {WORKSPACE_IMPLICIT, WORKSPACE_LOCAL, WORKSPACE_EXTERNAL, WORKSPACE_SHARED}
)


@dataclass(frozen=True)
class WorkspaceLayout:
    """One controlled workspace fact, without any source path."""

    name: str
    kind: str


@dataclass(frozen=True)
class BackupInventoryPlan:
    """Internal read-only plan; source paths are intentionally not public."""

    config_home: Path
    data_home: Path
    items: tuple[InventoryItem, ...]
    exclusions: tuple[InventoryExclusion, ...]
    same_directory: bool
    workspace_roots: tuple[Path, ...] = ()
    workspaces: tuple[WorkspaceLayout, ...] = ()
    include_data: bool = False
    market_stores: tuple[MarketStoreStatus, ...] = ()
    market_deduplicated: tuple[str, ...] = ()

    @property
    def coverage_complete(self) -> bool:
        return not any(exclusion.category == CATEGORY_UNRESOLVED for exclusion in self.exclusions)

    def _market_summary(self) -> dict[str, object]:
        if not self.include_data:
            return {
                "included": False,
                "reason": REASON_MARKET_DATA,
            }
        return {
            "included": True,
            "layout": "data_home/data",
            "stores": [
                {
                    "role": store.kind,
                    "path": store.path,
                    "state": store.state,
                }
                for store in self.market_stores
            ],
            "deduplicated": list(self.market_deduplicated),
        }

    def summary(self) -> dict[str, object]:
        """Return the caller-facing shape without absolute paths or secrets."""
        return {
            "inventory_version": INVENTORY_VERSION,
            "scope": INVENTORY_SCOPE,
            "complete_backup": False,
            "restore_ready": False,
            "coverage_complete": self.coverage_complete,
            "items": [
                {
                    "role": item.role,
                    "path": item.relative_path,
                    "kind": item.kind,
                    "files": len(item.files),
                    "bytes": item.bytes,
                }
                for item in self.items
            ],
            "excluded": [
                {
                    "role": exclusion.role,
                    "path": exclusion.relative_path,
                    "reason": exclusion.reason,
                    "category": exclusion.category,
                }
                for exclusion in self.exclusions
            ],
            "workspaces": [{"name": item.name, "kind": item.kind} for item in self.workspaces],
            "market_data": self._market_summary(),
        }


@dataclass(frozen=True)
class _Workspace:
    role: str
    local_relative: str
    external_relative: str
    local: Path
    external: Path | None
    reason: str | None
    kind: str = ""


def plan_profile_inventory(
    config_home: str | Path, data_home: str | Path, *, include_data: bool = False
) -> BackupInventoryPlan:
    """Build a read-only file inventory plan for one stopped, paired v1 profile.

    ``include_data`` opts in to a read-only plan of the known durable market
    layout under ``data_home/data``. The default remains unchanged: the market
    subtree is annotated as excluded and never enumerated.
    """
    try:
        source = _prepare_source(config_home, data_home, "manual")
    except ProfileBackupError as error:
        raise InventoryError(
            error.state, error.detail, stage=error.stage, inspection=error.inspection
        ) from None
    persisted = _read_persisted_directories(source.database)
    builder = _InventoryBuilder(source, persisted, include_data=include_data)
    plan = builder.build()
    try:
        _require_source_unchanged(source)
    except ProfileBackupError as error:
        raise InventoryError(
            error.state, error.detail, stage=error.stage, inspection=error.inspection
        ) from None
    return plan


class _InventoryBuilder:
    """Accumulates a deterministic plan while reading a stopped profile."""

    def __init__(
        self, source: _Source, persisted: dict[str, str], *, include_data: bool = False
    ) -> None:
        self.source = source
        self.config_root = source.config_root
        self.data_root = source.data_root
        self.same_directory = source.config_root == source.data_root
        self.persisted = persisted
        self.include_data = include_data
        self.market_stores: tuple[MarketStoreStatus, ...] = ()
        self.market_deduplicated: tuple[str, ...] = ()
        self.items: list[InventoryItem] = []
        self.exclusions: list[InventoryExclusion] = []
        self._seen: set[Path] = set()
        self.workspaces = {
            name: self._workspace(field, name, role, local, external)
            for field, name, role, local, external in WORKSPACES
        }

    def build(self) -> BackupInventoryPlan:
        self._add_core()
        nested = self._nested_external_roles()
        for workspace in self.workspaces.values():
            self._add_workspace(workspace, workspace.role in nested)
        self._scan_config_home()
        if self.include_data:
            self._scan_market_data()
        else:
            self._exclude("market_data", REASON_MARKET_DATA, CATEGORY_EXCLUDED, "data")
        self._finish()
        return BackupInventoryPlan(
            config_home=self.config_root,
            data_home=self.data_root,
            items=tuple(self.items),
            exclusions=tuple(self.exclusions),
            same_directory=self.same_directory,
            workspace_roots=self._workspace_roots(),
            workspaces=self._workspace_layouts(),
            include_data=self.include_data,
            market_stores=self.market_stores,
            market_deduplicated=self.market_deduplicated,
        )

    def _scan_market_data(self) -> None:
        """Merge the explicit market-data plan into this profile plan."""
        from quantide.migrations.market_data_inventory import scan_market_data

        result = scan_market_data(
            self.source,
            self.persisted,
            claim=self._claim,
            exclude=self._exclude,
        )
        self.items.extend(result.items)
        self.market_stores = result.stores
        self.market_deduplicated = result.deduplicated

    def _workspace_layouts(self) -> tuple[WorkspaceLayout, ...]:
        """Derive controlled layout facts from the checked workspace plan.

        The duplicate exclusion (only the later strategy workspace can emit it)
        marks the shared duplicate; every other workspace keeps the implicit /
        explicit-local / explicit-external fact resolved from its stored value.
        """
        duplicate_roles = {
            exclusion.role
            for exclusion in self.exclusions
            if exclusion.category == CATEGORY_DUPLICATE
        }
        layouts: list[WorkspaceLayout] = []
        for _field, name, role, _local, _external in WORKSPACES:
            workspace = self.workspaces[name]
            kind = WORKSPACE_SHARED if role in duplicate_roles else workspace.kind
            layouts.append(WorkspaceLayout(name, kind))
        return tuple(layouts)

    def _workspace_roots(self) -> tuple[Path, ...]:
        """Effective local/external workspace directories this profile uses."""
        roots: set[Path] = set()
        for workspace in self.workspaces.values():
            roots.add(workspace.local.absolute())
            if workspace.external is not None:
                roots.add(workspace.external.absolute())
        return tuple(sorted(roots, key=str))

    def _workspace(self, field: str, name: str, role: str, local: str, external: str) -> _Workspace:
        default = (self.config_root / name).absolute()
        raw = self.persisted.get(field, "")
        if not raw:
            return _Workspace(role, local, external, default, None, None, WORKSPACE_IMPLICIT)
        candidate = _expand_user_path(raw)
        if candidate is None:
            return _Workspace(role, local, external, default, None, REASON_UNSAFE)
        if "\x00" in raw or not candidate.is_absolute():
            reason = REASON_UNSAFE if "\x00" in raw else REASON_RELATIVE
            return _Workspace(role, local, external, default, None, reason)
        ancestor = _unsafe_ancestor(candidate)
        if ancestor is not None:
            return _Workspace(role, local, external, default, None, ancestor)
        try:
            effective = external_runtime_path(candidate)
            resolved = effective.resolve()
        except (OSError, RuntimeError, ValueError):
            return _Workspace(role, local, external, default, None, REASON_UNSAFE)
        if resolved == default:
            return _Workspace(role, local, external, default, None, None, WORKSPACE_LOCAL)
        if _overlaps(resolved, self.config_root, self.data_root):
            return _Workspace(role, local, external, default, None, REASON_OVERLAP)
        kind, _info = _entry_kind(resolved)
        if kind == _MISSING:
            return _Workspace(role, local, external, default, None, REASON_MISSING)
        if kind == _SYMLINK:
            return _Workspace(role, local, external, default, None, REASON_SYMLINK)
        if kind == _UNREADABLE:
            return _Workspace(role, local, external, default, None, REASON_UNREADABLE)
        if kind != _DIRECTORY:
            return _Workspace(role, local, external, default, None, REASON_NOT_DIRECTORY)
        return _Workspace(role, local, external, default, resolved, None, WORKSPACE_EXTERNAL)

    def _nested_external_roles(self) -> set[str]:
        """Return roles whose external roots nest and cannot be mapped safely."""
        externals = [
            (workspace.role, workspace.external)
            for workspace in self.workspaces.values()
            if workspace.reason is None and workspace.external is not None
        ]
        nested: set[str] = set()
        for index, (role, path) in enumerate(externals):
            for other_role, other in externals[index + 1 :]:
                if path == other:
                    continue
                if path.is_relative_to(other) or other.is_relative_to(path):
                    nested.update((role, other_role))
        return nested

    def _add_core(self) -> None:
        self._add_file("database", CORE[DATABASE_FILE_NAME][1], self.source.database)
        self._add_file(
            "config_manifest",
            CORE[CONFIG_MANIFEST_NAME][1],
            self.source.config_manifest,
        )
        self._add_file("data_manifest", CORE[DATA_MANIFEST_NAME][1], self.source.data_manifest)

    def _add_workspace(self, workspace: _Workspace, suppressed: bool) -> None:
        has_external = workspace.external is not None or workspace.reason is not None
        local_role = f"{workspace.role}_local" if has_external or suppressed else workspace.role
        self._add_local(local_role, workspace.local_relative, workspace.local)
        if workspace.reason is not None:
            self._exclude(
                workspace.role,
                workspace.reason,
                CATEGORY_UNRESOLVED,
                workspace.external_relative,
            )
            return
        if suppressed:
            self._exclude(
                workspace.role,
                REASON_NESTED_WORKSPACE,
                CATEGORY_UNRESOLVED,
                workspace.external_relative,
            )
            return
        if workspace.external is not None:
            self._add_tree(workspace.role, workspace.external_relative, workspace.external)

    def _add_local(self, role: str, relative: str, path: Path) -> None:
        kind, _info = _entry_kind(path)
        if kind == _MISSING:
            # Optional default workspace: absent is allowed.
            return
        if kind == _DIRECTORY:
            self._add_tree(role, relative, path)
        elif kind == _SYMLINK:
            self._exclude(role, REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
        elif kind == _UNREADABLE:
            self._exclude(role, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)
        else:
            self._exclude(role, REASON_NOT_DIRECTORY, CATEGORY_UNRESOLVED, relative)

    def _scan_config_home(self) -> None:
        skipped = {name for _, name, _, _, _ in WORKSPACES}
        try:
            entries = sorted(self.config_root.iterdir(), key=lambda item: item.name)
        except OSError:
            self._exclude("config_home", REASON_UNREADABLE, CATEGORY_UNRESOLVED, "config")
            return
        for entry in entries:
            if entry.name in CORE or entry.name in skipped:
                continue
            self._classify_config_entry(entry)

    def _classify_config_entry(self, entry: Path) -> None:
        name = entry.name
        relative = f"config/{name}"
        if name in CONFIG_FACT_DIRS:
            self._add_tree(*CONFIG_FACT_DIRS[name], entry)
        elif name in CONFIG_FACT_FILES:
            self._add_file(*CONFIG_FACT_FILES[name], entry)
        elif name in CONFIG_EXCLUSIONS:
            role, reason = CONFIG_EXCLUSIONS[name]
            self._exclude(role, reason, CATEGORY_EXCLUDED, relative)
        elif name in CONFIG_REGISTRATIONS:
            self._classify_registration(entry, *CONFIG_REGISTRATIONS[name], relative)
        elif _is_sidecar_name(name):
            self._exclude(
                "possible_sidecar", REASON_POSSIBLE_SIDECAR, CATEGORY_UNRESOLVED, relative
            )
        elif name.endswith(".lock"):
            self._exclude("lock_file", REASON_UNRECOGNIZED, CATEGORY_UNRESOLVED, relative)
        elif not (self.same_directory and name == "data"):
            self._exclude("unrecognized", REASON_UNRECOGNIZED, CATEGORY_UNRESOLVED, relative)

    def _classify_registration(self, entry: Path, role: str, reason: str, relative: str) -> None:
        """Exclude a known local-target registry only as an opaque regular file.

        The contents list host-local Agent paths, so the file is never opened or
        traversed. A same-named directory, link or special file is not provably
        this registry and stays a controlled unresolved entry.
        """
        kind, _info = _entry_kind(entry)
        if kind == _SYMLINK:
            self._exclude(role, REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
        elif kind == _DIRECTORY:
            self._exclude(role, REASON_NOT_REGULAR_FILE, CATEGORY_UNRESOLVED, relative)
        elif kind in (_UNREADABLE, _MISSING):
            self._exclude(role, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)
        elif kind != _REGULAR:
            self._exclude(role, REASON_NOT_REGULAR_FILE, CATEGORY_UNRESOLVED, relative)
        else:
            self._exclude(role, reason, CATEGORY_EXCLUDED, relative)

    def _add_file(self, role: str, relative: str, path: Path) -> None:
        kind, _info = _entry_kind(path)
        if kind == _SYMLINK:
            self._exclude(role, REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
            return
        if kind != _REGULAR:
            reason = (
                REASON_UNREADABLE if kind in (_UNREADABLE, _MISSING) else REASON_NOT_REGULAR_FILE
            )
            self._exclude(role, reason, CATEGORY_UNRESOLVED, relative)
            return
        if not self._claim(path, role, relative):
            return
        hashed = _hash_regular_file(path)
        if hashed is None:
            self._exclude(role, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)
            return
        size, digest, device, inode, mtime_ns = hashed
        self.items.append(
            InventoryItem(
                role=role,
                relative_path=relative,
                kind="file",
                files=(InventoryFile(role, relative, path, size, digest, device, inode, mtime_ns),),
            )
        )

    def _add_tree(self, role: str, relative: str, path: Path) -> None:
        kind, _info = _entry_kind(path)
        if kind == _SYMLINK:
            self._exclude(role, REASON_SYMLINK, CATEGORY_UNRESOLVED, relative)
            return
        if kind != _DIRECTORY:
            reason = REASON_UNREADABLE if kind in (_UNREADABLE, _MISSING) else REASON_NOT_DIRECTORY
            self._exclude(role, reason, CATEGORY_UNRESOLVED, relative)
            return
        if not self._claim(path, role, relative):
            return
        files, failures, empty_directories = _scan_tree(role, relative, path)
        for failure_role, reason, failure_relative in failures:
            self._exclude(failure_role, reason, CATEGORY_UNRESOLVED, failure_relative)
        self.items.append(
            InventoryItem(
                role=role,
                relative_path=relative,
                kind="tree",
                files=tuple(files),
                empty_directories=empty_directories,
            )
        )

    def _claim(self, path: Path, role: str, relative: str) -> bool:
        try:
            key = path.resolve()
        except (OSError, RuntimeError):
            self._exclude(role, REASON_UNREADABLE, CATEGORY_UNRESOLVED, relative)
            return False
        if key in self._seen:
            self._exclude(role, REASON_DUPLICATE, CATEGORY_DUPLICATE, relative)
            return False
        self._seen.add(key)
        return True

    def _exclude(self, role: str, reason: str, category: str, relative: str) -> None:
        self.exclusions.append(
            InventoryExclusion(role=role, reason=reason, category=category, relative_path=relative)
        )

    def _finish(self) -> None:
        self.items.sort(key=lambda item: (item.relative_path, item.role))
        self.exclusions.sort(key=lambda item: (item.relative_path, item.role, item.reason))


def _read_persisted_directories(database: Path) -> dict[str, str]:
    try:
        connection = open_read_only_database(database)
    except sqlite3.Error:
        raise InventoryError(
            StorageState.UNKNOWN, "无法只读打开 profile 数据库", stage="source"
        ) from None
    try:
        row = connection.execute(
            "SELECT factor_dir, strategy_dir FROM app_state WHERE id = 1"
        ).fetchone()
    except sqlite3.Error:
        raise InventoryError(
            StorageState.UNKNOWN, "无法读取 profile 工作目录设置", stage="source"
        ) from None
    finally:
        connection.close()
    if not row:
        return {"factor_dir": "", "strategy_dir": ""}
    return {
        "factor_dir": str(row[0] or "").strip(),
        "strategy_dir": str(row[1] or "").strip(),
    }


def _scan_tree(
    role: str, relative: str, root: Path
) -> tuple[list[InventoryFile], list[tuple[str, str, str]], int]:
    files: list[InventoryFile] = []
    failures: list[tuple[str, str, str]] = []
    visited: list[Path] = []

    def on_error(error: OSError) -> None:
        name = getattr(error, "filename", None)
        target = (
            _tree_relative(relative, root, Path(os.fsdecode(name)))
            if name is not None
            else relative
        )
        failures.append((role, REASON_UNREADABLE, target))

    for directory, dirnames, filenames in os.walk(root, followlinks=False, onerror=on_error):
        dirnames.sort()
        filenames.sort()
        visited.append(Path(directory))
        _prune_symlinked_dirs(role, relative, root, directory, dirnames, failures)
        for name in filenames:
            candidate = Path(directory) / name
            item_relative = _tree_relative(relative, root, candidate)
            _classify_tree_file(role, candidate, item_relative, files, failures)
    return files, failures, _empty_directory_count(root, visited, files)


def _empty_directory_count(root: Path, visited: list[Path], files: list[InventoryFile]) -> int:
    with_files: set[Path] = set()
    for file in files:
        current = file.source.parent
        while current != root and root in current.parents:
            with_files.add(current)
            current = current.parent
    return sum(1 for directory in visited if directory != root and directory not in with_files)


def _prune_symlinked_dirs(
    role: str,
    relative: str,
    root: Path,
    directory: str,
    dirnames: list[str],
    failures: list[tuple[str, str, str]],
) -> None:
    for name in list(dirnames):
        candidate = Path(directory) / name
        if candidate.is_symlink():
            dirnames.remove(name)
            failures.append((role, REASON_SYMLINK, _tree_relative(relative, root, candidate)))


def _classify_tree_file(
    role: str,
    candidate: Path,
    item_relative: str,
    files: list[InventoryFile],
    failures: list[tuple[str, str, str]],
) -> None:
    kind, _info = _entry_kind(candidate)
    if kind == _SYMLINK:
        failures.append((role, REASON_SYMLINK, item_relative))
        return
    if kind != _REGULAR:
        reason = REASON_UNREADABLE if kind in (_UNREADABLE, _MISSING) else REASON_NOT_REGULAR_FILE
        failures.append((role, reason, item_relative))
        return
    if candidate.name in _KNOWN_SECRET_NAMES:
        failures.append((role, REASON_SECRET, item_relative))
        return
    if _is_sidecar_name(candidate.name):
        failures.append((role, REASON_POSSIBLE_SIDECAR, item_relative))
        return
    hashed = _hash_regular_file(candidate)
    if hashed is None:
        failures.append((role, REASON_UNREADABLE, item_relative))
        return
    size, digest, device, inode, mtime_ns = hashed
    files.append(
        InventoryFile(role, item_relative, candidate, size, digest, device, inode, mtime_ns)
    )


def _entry_kind(path: Path) -> tuple[str, os.stat_result | None]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return _MISSING, None
    except (OSError, ValueError):
        return _UNREADABLE, None
    if stat.S_ISLNK(info.st_mode):
        return _SYMLINK, info
    if stat.S_ISDIR(info.st_mode):
        return _DIRECTORY, info
    if stat.S_ISREG(info.st_mode):
        return _REGULAR, info
    return _OTHER, info


def _expand_user_path(raw: str) -> Path | None:
    """Expand ``~`` safely, rejecting unresolvable ``~account`` prefixes on Windows."""
    try:
        if os.name == "nt" and raw.startswith("~") and len(raw) > 1 and raw[1] not in ("/", "\\"):
            home_token = raw.split("/", 1)[0].split("\\", 1)[0]
            if not Path(home_token).expanduser().exists():
                return None
        return Path(raw).expanduser()
    except (RuntimeError, ValueError, OSError):
        return None


def _unsafe_ancestor(candidate: Path) -> str | None:
    """Reject a configured path that is not safely traversable as written.

    Every literal component is inspected in order before ``..`` can normalise
    the path, so ``alias/../real`` cannot hide ``alias`` and no missing or
    non-directory prefix can be folded away by ``resolve()``. The final
    component is included: a symlinked workspace is never traversed.

    - a missing intermediate prefix is ``unreachable_prefix``;
    - a missing final component is ``missing_configured_directory``;
    - a non-directory prefix (e.g. a regular file before ``..``) is
      ``unreachable_prefix``;
    - any other unreadable/invalid component is ``unsafe_path``;
    - a symlink is ``symlink`` unless it is an exact privileged platform alias
      (``/tmp``, ``/var``, ``/etc``, ``/home``) used as an ancestor.

    Unconfigured optional default directories never reach this function, so
    their absence stays allowed; only an explicitly configured path is refused.
    """
    parts = candidate.parts
    start = 1 if candidate.anchor else 0
    components = parts[start:]
    current = Path(candidate.anchor) if candidate.anchor else Path()
    final_index = len(components) - 1
    for index, part in enumerate(components):
        current = current / part
        reason = _component_reason(current, index == final_index)
        if reason is not None:
            return reason
    return None


def _component_reason(path: Path, is_final: bool) -> str | None:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return REASON_MISSING if is_final else REASON_UNREACHABLE_PREFIX
    except NotADirectoryError:
        return REASON_UNREACHABLE_PREFIX
    except (OSError, ValueError):
        return REASON_UNSAFE
    if stat.S_ISLNK(mode):
        return None if (not is_final and _is_system_alias(path)) else REASON_SYMLINK
    if not is_final and not stat.S_ISDIR(mode):
        return REASON_UNREACHABLE_PREFIX
    return None


def _is_system_alias(path: Path) -> bool:
    return os.name != "nt" and str(path) in _SYSTEM_ALIAS_ROOTS


_HASH_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


def _hash_regular_file(path: Path) -> tuple[int, str, int, int, int] | None:
    """Hash one regular file without blocking on FIFOs or following symlinks.

    Returns ``(size, sha256, device, inode, mtime_ns)`` taken from the open
    descriptor, so callers can bind later work to the exact file they read.
    """
    try:
        descriptor = os.open(path, _HASH_OPEN_FLAGS)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        digest = hashlib.sha256()
        while True:
            chunk = os.read(descriptor, _HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
        return (
            info.st_size,
            digest.hexdigest(),
            info.st_dev,
            info.st_ino,
            info.st_mtime_ns,
        )
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _tree_relative(relative: str, root: Path, candidate: Path) -> str:
    try:
        suffix = candidate.relative_to(root).as_posix()
    except ValueError:
        return relative
    return f"{relative}/{suffix}" if suffix else relative


def _is_sidecar_name(name: str) -> bool:
    return any(name.endswith(suffix) for suffix in _SIDECAR_SUFFIXES)


def _overlaps(candidate: Path, config_root: Path, data_root: Path) -> bool:
    for root in (config_root, data_root):
        resolved = root.absolute()
        if (
            candidate == resolved
            or candidate.is_relative_to(resolved)
            or resolved.is_relative_to(candidate)
        ):
            return True
    return False


__all__ = [
    "BackupInventoryPlan",
    "InventoryError",
    "InventoryExclusion",
    "InventoryFile",
    "InventoryItem",
    "plan_profile_inventory",
]
