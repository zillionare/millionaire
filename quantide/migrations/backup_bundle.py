"""Assemble a candidate profile bundle from accepted core and staging parts.

This slice composes two already-accepted primitives for one explicit, stopped,
paired v1 profile:

- ``profile_core`` — the cold SQLite snapshot plus the two original v1
  manifests, produced by :mod:`quantide.migrations.profile_backup`;
- ``user_files_stage`` — the trusted non-core file copy produced by
  :mod:`quantide.migrations.user_staging`.

The entry point regenerates the profile itself; it never accepts caller-supplied
subdirectories, manifests or digests as authorisation. It re-plans the inventory
before and after both stages, re-checks the source database/manifests, and only
then writes one bundle-level manifest as the completion marker. That manifest
uses the candidate scope ``profile_bundle_candidate`` and keeps
``complete_backup=false`` / ``restore_ready=false``: it is not a full restorable
backup, and recovery semantics remain a later slice.

The database entry records the **SQLite backup-API snapshot** hash, which is not
the raw source database file bytes; the two manifests keep their original source
bytes. :func:`verify_profile_bundle` re-verifies the nested profile_core contract
(including SQLite integrity and manifest pairing), the exact user-file set and
every role/byte/hash from the bundle root alone, so it works when the original
profile paths are gone. It cannot authenticate a malicious whole-bundle rewrite
because the manifest is unsigned; it only detects missing, extra, linked,
cross-directory, mistyped or hash-mismatched content.

``profile_core`` keeps its own independent contract and remains verifiable on its
own. The manifest also records one controlled layout fact per workspace (implicit
default, explicit local default, explicit external root or shared ownership),
derived from the same checked inventory plan, plus one controlled profile-root
layout fact (``same_directory`` or ``separate``) derived from the checked source
config/data roots. The facts contain no source path and are cross-checked
offline against the shared exclusion/limitation evidence; market data and empty
directories stay out of scope and are reported as exclusions/limitations, not as
restore-ready facts.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import StorageState
from quantide.migrations.backup_inventory import (
    CATEGORY_DUPLICATE,
    CATEGORY_EXCLUDED,
    BackupInventoryPlan,
    InventoryFile,
    WorkspaceLayout,
)
from quantide.migrations.backup_manifest import (
    BACKUP_MANIFEST_NAME,
    ManifestError,
    _format_created_at,
    _parse_created_at,
    _publish_exclusive,
    _validate_relative_path,
)
from quantide.migrations.baseline import BASELINE_VERSION
from quantide.migrations.bundle_semantics import (
    allowed_user_roles,
    exclusion_problem,
    parse_workspace_layout,
    user_path_problem,
    workspace_evidence_problem,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.profile_backup import (
    _INCLUDES as _PROFILE_INCLUDES,
)
from quantide.migrations.profile_backup import (
    CONFIG_MANIFEST_RELATIVE_PATH,
    DATA_MANIFEST_RELATIVE_PATH,
    DATABASE_RELATIVE_PATH,
    ProfileBackupError,
    ProfileBackupManifest,
    _Cleanup,
    _create_profile_backup_with_ownership,
    _is_sha256,
)
from quantide.migrations.user_staging import (
    LIMITATION_EMPTY_DIRECTORIES,
    LIMITATION_SHARED_WORKSPACE,
    StagingError,
    UserStagingResult,
    _cleanup,
    _create_root,
    _Created,
    _ExpectedFile,
    _hash_stream,
    _is_owned_dir_chain,
    _open_staged,
    _plan,
    _plan_files,
    _prepare_destination,
    _stage_with_ownership,
    verify_owned_tree,
)
from quantide.storage_versions import CONFIG_VERSION, DATA_LAYOUT_VERSION

BUNDLE_VERSION = 3
BUNDLE_SCOPE = "profile_bundle_candidate"
BUNDLE_MANIFEST_NAME = "bundle_manifest.json"
CORE_DIRECTORY = "profile_core"
USER_DIRECTORY = "user_files"

_ORIGIN_DATABASE = "sqlite_backup_snapshot"
_ORIGIN_MANIFEST = "preserved_source_bytes"
_ORIGIN_CORE_MANIFEST = "generated_core_manifest"
_ORIGIN_USER = "staged_source_bytes"

_CORE_FILE_ROLES = (
    ("database", f"{CORE_DIRECTORY}/{DATABASE_RELATIVE_PATH}"),
    ("config_manifest", f"{CORE_DIRECTORY}/{CONFIG_MANIFEST_RELATIVE_PATH}"),
    ("data_manifest", f"{CORE_DIRECTORY}/{DATA_MANIFEST_RELATIVE_PATH}"),
)
_CORE_MANIFEST_PATH = f"{CORE_DIRECTORY}/{BACKUP_MANIFEST_NAME}"
_CORE_ROLES = frozenset({"database", "config_manifest", "data_manifest"})

_TOP_KEYS = frozenset(
    {
        "bundle_version",
        "scope",
        "complete_backup",
        "restore_ready",
        "reason",
        "created_at",
        "profile_layout",
        "versions",
        "includes",
        "core_manifest",
        "core_files",
        "user_files",
        "workspaces",
        "excluded",
        "limitations",
    }
)
LAYOUT_SAME_DIRECTORY = "same_directory"
LAYOUT_SEPARATE = "separate"
LAYOUT_KINDS = frozenset({LAYOUT_SAME_DIRECTORY, LAYOUT_SEPARATE})
_VERSION_KEYS = frozenset({"db_schema", "config", "data_layout"})
_EXPECTED_VERSIONS = {
    "db_schema": BASELINE_VERSION,
    "config": CONFIG_VERSION,
    "data_layout": DATA_LAYOUT_VERSION,
}
_FILE_KEYS = frozenset({"path", "role", "origin", "bytes", "sha256"})
_CORE_MANIFEST_KEYS = frozenset({"path", "bytes", "sha256"})
_EXCLUSION_KEYS = frozenset({"role", "path", "reason", "category"})
_INCLUDES = {**_PROFILE_INCLUDES, "user_files": True}
_INCLUDE_KEYS = frozenset(_INCLUDES)
_LIMITATIONS = frozenset({LIMITATION_EMPTY_DIRECTORIES, LIMITATION_SHARED_WORKSPACE})
_REASONS = frozenset({"manual", "upgrade"})
_MAX_MANIFEST_BYTES = 8 * 1024 * 1024
_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class BundleError(StorageGateError):
    """A candidate bundle was refused or failed at a named stage."""


class BundleVersionError(BundleError):
    """The bundle format or storage versions are outside this build's support."""


@dataclass(frozen=True)
class BundleFile:
    """One declared file in the candidate bundle."""

    path: str
    role: str
    origin: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class BundleExclusion:
    """One controlled exclusion recorded in the bundle manifest."""

    role: str
    path: str
    reason: str
    category: str


@dataclass(frozen=True)
class ProfileBundleManifest:
    """Strictly verified metadata for one candidate profile bundle."""

    root: Path
    manifest_path: Path
    created_at: str
    reason: str
    versions: dict[str, int]
    core_files: tuple[BundleFile, ...]
    user_files: tuple[BundleFile, ...]
    exclusions: tuple[BundleExclusion, ...]
    limitations: tuple[str, ...]
    workspaces: tuple[WorkspaceLayout, ...] = ()
    profile_layout: str = LAYOUT_SEPARATE

    def summary(self) -> dict[str, object]:
        """Return caller-facing facts without absolute source paths or secrets."""
        return {
            "bundle_version": BUNDLE_VERSION,
            "scope": BUNDLE_SCOPE,
            "complete_backup": False,
            "restore_ready": False,
            "created_at": self.created_at,
            "profile_layout": self.profile_layout,
            "versions": dict(self.versions),
            "core_files": [
                {
                    "path": item.path,
                    "role": item.role,
                    "origin": item.origin,
                    "bytes": item.bytes,
                    "sha256": item.sha256,
                }
                for item in self.core_files
            ],
            "user_files": [
                {
                    "path": item.path,
                    "role": item.role,
                    "origin": item.origin,
                    "bytes": item.bytes,
                    "sha256": item.sha256,
                }
                for item in self.user_files
            ],
            "workspaces": [{"name": item.name, "kind": item.kind} for item in self.workspaces],
            "excluded": [
                {
                    "role": item.role,
                    "path": item.path,
                    "reason": item.reason,
                    "category": item.category,
                }
                for item in self.exclusions
            ],
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class _ParsedBundle:
    created_at: str
    reason: str
    versions: dict[str, int]
    core_manifest: BundleFile
    core_files: tuple[BundleFile, ...]
    user_files: tuple[BundleFile, ...]
    workspaces: tuple[WorkspaceLayout, ...]
    profile_layout: str
    exclusions: tuple[BundleExclusion, ...]
    limitations: tuple[str, ...]


def create_profile_bundle(
    config_home: str | Path,
    data_home: str | Path,
    destination: str | Path,
    *,
    reason: str = "manual",
    created_at: datetime.datetime | None = None,
) -> ProfileBundleManifest:
    """Assemble one candidate bundle for a stopped, paired v1 profile."""
    if reason not in _REASONS:
        raise BundleError(StorageState.UNKNOWN, "备份用途不在允许范围", stage="manifest")
    created = _Created()
    try:
        assembly = _assemble(config_home, data_home, destination, created, reason, created_at)
        _publish_bundle_manifest(assembly.root, assembly.payload, created)
        return verify_profile_bundle(assembly.root)
    except BundleError:
        _cleanup(created)
        raise
    except (ProfileBackupError, StagingError, ManifestError) as error:
        _cleanup(created)
        raise BundleError(error.state, error.detail, stage=error.stage) from None
    except BaseException:
        _cleanup(created)
        raise


@dataclass(frozen=True)
class _Assembly:
    root: Path
    payload: dict[str, object]


def _assemble(
    config_home: str | Path,
    data_home: str | Path,
    destination: str | Path,
    created: _Created,
    reason: str,
    created_at: datetime.datetime | None,
) -> _Assembly:
    plan = _inventory(config_home, data_home)
    _require_complete_bundle(plan)
    root = _prepare_destination(destination, plan)
    _create_root(root, created)
    core = _build_core(config_home, data_home, root / CORE_DIRECTORY, created, reason, created_at)
    staged, staging_created = _stage_with_ownership(config_home, data_home, root / USER_DIRECTORY)
    _merge_ledger(created, staging_created)
    _require_plan_equal(plan, _inventory(config_home, data_home))
    _require_core_matches_plan(core, plan)
    _require_user_matches_plan(staged, plan)
    core_entries, core_manifest = _core_entries(core, root / CORE_DIRECTORY, created)
    user_entries = _user_entries(staged)
    _verify_writer_tree(root, core_entries + (core_manifest,) + user_entries, created)
    return _Assembly(
        root=root,
        payload=_bundle_payload(
            core,
            core_manifest,
            core_entries,
            user_entries,
            plan,
            staged,
            reason,
            created_at,
        ),
    )


def verify_profile_bundle(bundle_root: str | Path) -> ProfileBundleManifest:
    """Read-only verification of a candidate bundle from its root alone."""
    root = _bundle_directory(bundle_root)
    try:
        payload = _read_bundle_manifest(root / BUNDLE_MANIFEST_NAME)
        parsed = _parse_bundle(payload)
        from quantide.migrations.bundle_verify import verify_bundle_contents

        verify_bundle_contents(root, parsed)
    except ManifestError as error:
        raise BundleError(error.state, error.detail, stage=error.stage) from None
    return ProfileBundleManifest(
        root=root,
        manifest_path=(root / BUNDLE_MANIFEST_NAME).resolve(),
        created_at=parsed.created_at,
        reason=parsed.reason,
        versions=parsed.versions,
        core_files=parsed.core_files,
        user_files=parsed.user_files,
        exclusions=parsed.exclusions,
        limitations=parsed.limitations,
        workspaces=parsed.workspaces,
        profile_layout=parsed.profile_layout,
    )


def _inventory(config_home: str | Path, data_home: str | Path) -> BackupInventoryPlan:
    try:
        return _plan(config_home, data_home)
    except StagingError as error:
        raise BundleError(error.state, error.detail, stage=error.stage) from None


def _require_complete_bundle(plan: BackupInventoryPlan) -> None:
    if not plan.coverage_complete:
        raise BundleError(StorageState.UNKNOWN, "清单包含未解析内容，拒绝组装", stage="plan")


def _build_core(
    config_home: str | Path,
    data_home: str | Path,
    core_root: Path,
    created: _Created,
    reason: str,
    created_at: datetime.datetime | None,
) -> ProfileBackupManifest:
    """Create the core part and register its real creation receipt.

    The core module returns the private ``_Cleanup`` ledger accumulated as it
    created and published each artifact. We adopt those exact ``(device, inode)``
    identities (never a later lstat of the paths) into the bundle ledger and
    verify the ownership chain from the bundle root to every core component
    before any core file is read, the completion marker is written, or cleanup
    runs. A replaced nested ``backup_manifest.json``, ``config`` directory or
    core root is refused; foreign content is preserved.
    """
    try:
        core, receipt = _create_profile_backup_with_ownership(
            config_home, data_home, core_root, reason=reason, created_at=created_at
        )
    except ProfileBackupError:
        raise
    _merge_core_receipt(created, receipt)
    _require_owned_core(created, core_root)
    return core


def _merge_core_receipt(created: _Created, receipt: _Cleanup) -> None:
    """Adopt the core module's ``_Cleanup`` identities into the bundle ledger.

    The receipt holds the ``(path, device, inode)`` captured when each directory
    was created or each file was published; nothing here re-stats a path.
    """
    for item in receipt.directories:
        created.add_dir(item.path, item.device, item.inode)
    for item in receipt.files:
        created.add_file(item.path, item.device, item.inode)


def _require_owned_core(created: _Created, core_root: Path) -> None:
    """Refuse unless every core component is still this run's own artifact."""
    for directory in (core_root, core_root / "config"):
        if not _is_owned_dir_chain(directory, created):
            raise BundleError(
                StorageState.UNKNOWN,
                "核心备份目录失去归属或已被替换，拒绝继续",
                stage="target",
            )
    expected = (
        DATABASE_RELATIVE_PATH,
        CONFIG_MANIFEST_RELATIVE_PATH,
        DATA_MANIFEST_RELATIVE_PATH,
        BACKUP_MANIFEST_NAME,
    )
    for relative in expected:
        path = core_root / relative
        identity = created.file_identity(path)
        if identity is None:
            raise BundleError(StorageState.UNKNOWN, "核心备份文件缺少创建凭据", stage="target")
        try:
            info = os.lstat(path)
        except OSError:
            raise BundleError(
                StorageState.UNKNOWN,
                "核心备份文件失去归属或已被替换，拒绝继续",
                stage="target",
            ) from None
        # lstat only: confirm the path still names the file this run published
        # without opening a possibly-foreign replacement.
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
            raise BundleError(
                StorageState.UNKNOWN,
                "核心备份文件失去归属或已被替换，拒绝继续",
                stage="target",
            )


def _merge_ledger(into: _Created, other: _Created) -> None:
    for path, device, inode in other.files:
        into.add_file(path, device, inode)
    for path, device, inode in other.dirs:
        into.add_dir(path, device, inode)


def _require_plan_equal(before: BackupInventoryPlan, after: BackupInventoryPlan) -> None:
    changed = (
        after.config_home != before.config_home
        or after.data_home != before.data_home
        or after.workspace_roots != before.workspace_roots
        or after.items != before.items
        or after.exclusions != before.exclusions
        or not after.coverage_complete
    )
    if changed:
        raise BundleError(
            StorageState.UNKNOWN,
            "来源 profile 在组装期间发生变化，拒绝完成",
            stage="source",
        )


def _plan_core_files(plan: BackupInventoryPlan) -> dict[str, InventoryFile]:
    files: dict[str, InventoryFile] = {}
    for item in plan.items:
        if item.role in _CORE_ROLES and item.files:
            files[item.role] = item.files[0]
    if set(files) != _CORE_ROLES:
        raise BundleError(StorageState.UNKNOWN, "来源清单缺少核心文件", stage="plan")
    return files


def _require_core_matches_plan(core: ProfileBackupManifest, plan: BackupInventoryPlan) -> None:
    planned = _plan_core_files(plan)
    declared = {item.role: item for item in core.files}
    if set(declared) != _CORE_ROLES:
        raise BundleError(StorageState.UNKNOWN, "核心备份文件集合不完整", stage="verify")
    for role in ("config_manifest", "data_manifest"):
        entry = declared[role]
        expected = planned[role]
        if entry.bytes != expected.bytes or entry.sha256 != expected.sha256:
            raise BundleError(
                StorageState.UNKNOWN,
                "核心清单与来源 profile 不是同一套",
                stage="source",
            )


def _require_user_matches_plan(staged: UserStagingResult, plan: BackupInventoryPlan) -> None:
    wanted = {
        (item.role, item.relative_path, item.bytes, item.sha256) for item in _plan_files(plan)
    }
    actual = {(item.role, item.relative_path, item.bytes, item.sha256) for item in staged.files}
    if wanted != actual:
        raise BundleError(
            StorageState.UNKNOWN,
            "用户文件暂存与来源清单不是同一套",
            stage="source",
        )


def _core_entries(
    core: ProfileBackupManifest, core_root: Path, created: _Created
) -> tuple[tuple[BundleFile, ...], BundleFile]:
    entries: list[BundleFile] = []
    for item in core.files:
        origin = _ORIGIN_DATABASE if item.role == "database" else _ORIGIN_MANIFEST
        entries.append(
            BundleFile(
                path=f"{CORE_DIRECTORY}/{item.path}",
                role=item.role,
                origin=origin,
                bytes=item.bytes,
                sha256=item.sha256,
            )
        )
    manifest_path = core_root / BACKUP_MANIFEST_NAME
    # Read the nested manifest only through the descriptor this run created, so
    # a same-name replacement in a different inode is refused rather than hashed
    # into the bundle declaration.
    try:
        descriptor = _open_staged(manifest_path, created, stage="verify")
    except StagingError:
        raise BundleError(
            StorageState.UNKNOWN, "核心备份清单失去归属或已被替换", stage="target"
        ) from None
    try:
        digest, size = _hash_stream(descriptor)
    except OSError:
        raise BundleError(StorageState.UNKNOWN, "无法读取核心备份清单", stage="verify") from None
    finally:
        os.close(descriptor)
    manifest = BundleFile(
        path=_CORE_MANIFEST_PATH,
        role="core_manifest",
        origin=_ORIGIN_CORE_MANIFEST,
        bytes=size,
        sha256=digest,
    )
    return tuple(entries), manifest


def _user_entries(staged: UserStagingResult) -> tuple[BundleFile, ...]:
    return tuple(
        BundleFile(
            path=f"{USER_DIRECTORY}/{item.relative_path}",
            role=item.role,
            origin=_ORIGIN_USER,
            bytes=item.bytes,
            sha256=item.sha256,
        )
        for item in staged.files
    )


def _verify_writer_tree(root: Path, entries: tuple[BundleFile, ...], created: _Created) -> None:
    dirs, files = _layout_for(root, entries)
    dirs.add((USER_DIRECTORY,))
    verify_owned_tree(root, dirs, files, created, stage="verify")


def _layout_for(
    root: Path, entries: tuple[BundleFile, ...]
) -> tuple[set[tuple[str, ...]], dict[tuple[str, ...], _ExpectedFile]]:
    dirs: set[tuple[str, ...]] = set()
    files: dict[tuple[str, ...], _ExpectedFile] = {}
    for entry in entries:
        parts = tuple(entry.path.split("/"))
        files[parts] = _ExpectedFile(
            bytes=entry.bytes, sha256=entry.sha256, path=root.joinpath(*parts)
        )
        for index in range(1, len(parts)):
            dirs.add(parts[:index])
    return dirs, files


def _bundle_payload(
    core: ProfileBackupManifest,
    core_manifest: BundleFile,
    core_entries: tuple[BundleFile, ...],
    user_entries: tuple[BundleFile, ...],
    plan: BackupInventoryPlan,
    staged: UserStagingResult,
    reason: str,
    created_at: datetime.datetime | None,
) -> dict[str, object]:
    return {
        "bundle_version": BUNDLE_VERSION,
        "scope": BUNDLE_SCOPE,
        "complete_backup": False,
        "restore_ready": False,
        "reason": reason,
        "created_at": _format_created_at(created_at),
        "profile_layout": (LAYOUT_SAME_DIRECTORY if plan.same_directory else LAYOUT_SEPARATE),
        "versions": {
            "db_schema": core.db_schema,
            "config": core.config_version,
            "data_layout": core.data_layout_version,
        },
        "includes": dict(_INCLUDES),
        "core_manifest": _file_payload(core_manifest, core_manifest=True),
        "core_files": [_file_payload(item) for item in core_entries],
        "user_files": [_file_payload(item) for item in user_entries],
        "workspaces": [{"name": item.name, "kind": item.kind} for item in plan.workspaces],
        "excluded": [
            {
                "role": item.role,
                "path": item.relative_path,
                "reason": item.reason,
                "category": item.category,
            }
            for item in plan.exclusions
            if item.category in (CATEGORY_EXCLUDED, CATEGORY_DUPLICATE)
        ],
        "limitations": list(staged.limitations),
    }


def _file_payload(item: BundleFile, *, core_manifest: bool = False) -> dict[str, object]:
    if core_manifest:
        return {"path": item.path, "bytes": item.bytes, "sha256": item.sha256}
    return {
        "path": item.path,
        "role": item.role,
        "origin": item.origin,
        "bytes": item.bytes,
        "sha256": item.sha256,
    }


def _publish_bundle_manifest(root: Path, payload: dict[str, object], created: _Created) -> None:
    data = _encode(payload)
    try:
        device, inode = _publish_exclusive(root / BUNDLE_MANIFEST_NAME, data, kind="包级清单")
    except ManifestError as error:
        raise BundleError(error.state, error.detail, stage=error.stage) from None
    created.add_file(root / BUNDLE_MANIFEST_NAME, device, inode)


def _encode(payload: dict[str, object]) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")


def _bundle_directory(value: str | Path) -> Path:
    raw = Path(value).expanduser().absolute()
    if raw.is_symlink():
        raise BundleError(StorageState.UNKNOWN, "包根不能是符号链接", stage="path")
    try:
        root = external_runtime_path(value).resolve()
    except (OSError, ValueError):
        raise BundleError(StorageState.UNKNOWN, "包根必须位于源码树之外", stage="path") from None
    if not root.is_dir():
        raise BundleError(StorageState.MISSING, "包根不存在或不是目录", stage="path")
    return root


def _read_bundle_manifest(path: Path) -> dict[str, object]:
    if not os.path.lexists(path):
        raise BundleError(StorageState.MISSING, "包级清单不存在", stage="manifest")
    if path.is_symlink() or not path.is_file():
        raise BundleError(StorageState.UNKNOWN, "包级清单必须是普通文件", stage="manifest")
    try:
        size = path.stat().st_size
    except OSError:
        raise BundleError(StorageState.UNKNOWN, "无法读取包级清单", stage="manifest") from None
    if size == 0 or size > _MAX_MANIFEST_BYTES:
        raise BundleError(StorageState.UNKNOWN, "包级清单大小不在允许范围", stage="manifest")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise BundleError(StorageState.UNKNOWN, "包级清单不是有效 JSON", stage="manifest") from None
    if not isinstance(payload, dict):
        raise BundleError(StorageState.UNKNOWN, "包级清单顶层必须是 JSON 对象", stage="manifest")
    return payload


def _parse_bundle(payload: dict[str, object]) -> _ParsedBundle:
    if set(payload) != _TOP_KEYS:
        raise BundleError(StorageState.UNKNOWN, "包级清单字段集合不符合契约", stage="manifest")
    version = payload["bundle_version"]
    if type(version) is not int or version != BUNDLE_VERSION:
        raise BundleVersionError(StorageState.UNKNOWN, "包级清单版本不受支持", stage="manifest")
    if payload["scope"] != BUNDLE_SCOPE:
        raise BundleError(StorageState.UNKNOWN, "包级清单范围不是候选包", stage="manifest")
    if payload["complete_backup"] is not False:
        raise BundleError(StorageState.UNKNOWN, "包级清单不得声明为完整备份", stage="manifest")
    if payload["restore_ready"] is not False:
        raise BundleError(StorageState.UNKNOWN, "包级清单不得声明可恢复", stage="manifest")
    reason = payload["reason"]
    if not isinstance(reason, str) or reason not in _REASONS:
        raise BundleError(StorageState.UNKNOWN, "包级清单用途不在允许范围", stage="manifest")
    created_at = _parse_created_at(payload["created_at"])
    versions = _parse_versions(payload["versions"])
    _parse_includes(payload["includes"])
    core_manifest = _parse_core_manifest(payload["core_manifest"])
    core_files = _parse_core_files(payload["core_files"])
    user_files = _parse_user_files(payload["user_files"])
    problem = user_path_problem([item.path[len(f"{USER_DIRECTORY}/") :] for item in user_files])
    if problem is not None:
        raise BundleError(
            StorageState.UNKNOWN, "包级用户文件路径不可移植或存在别名冲突", stage="path"
        )
    exclusions = _parse_exclusions(payload["excluded"])
    limitations = _parse_limitations(payload["limitations"])
    workspaces = _parse_workspaces(payload["workspaces"])
    profile_layout = payload["profile_layout"]
    if not isinstance(profile_layout, str) or profile_layout not in LAYOUT_KINDS:
        raise BundleError(StorageState.UNKNOWN, "包级 profile 根布局事实不合法", stage="manifest")
    problem = exclusion_problem(
        [(item.role, item.path, item.reason, item.category) for item in exclusions],
        [(item.path[len(f"{USER_DIRECTORY}/") :], item.role) for item in user_files],
        limitations,
    )
    if problem is not None:
        raise BundleError(
            StorageState.UNKNOWN, "包级排除项与受控清单或限制不一致", stage="manifest"
        )
    _check_workspace_evidence(workspaces, exclusions, limitations)
    return _ParsedBundle(
        created_at=created_at,
        reason=reason,
        versions=versions,
        core_manifest=core_manifest,
        core_files=core_files,
        user_files=user_files,
        workspaces=workspaces,
        profile_layout=profile_layout,
        exclusions=exclusions,
        limitations=limitations,
    )


def _parse_versions(value: object) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != _VERSION_KEYS:
        raise BundleError(StorageState.UNKNOWN, "包级清单版本字段不符合契约", stage="manifest")
    mismatched = any(
        type(value[key]) is not int or value[key] != wanted
        for key, wanted in _EXPECTED_VERSIONS.items()
    )
    if mismatched:
        raise BundleVersionError(StorageState.UNKNOWN, "包级清单版本不在支持范围", stage="manifest")
    return dict(_EXPECTED_VERSIONS)


def _parse_includes(value: object) -> None:
    if not isinstance(value, dict) or set(value) != _INCLUDE_KEYS:
        raise BundleError(StorageState.UNKNOWN, "包级清单包含范围字段不符合契约", stage="manifest")
    for key, wanted in _INCLUDES.items():
        actual = value[key]
        if type(actual) is not bool or actual is not wanted:
            raise BundleError(StorageState.UNKNOWN, "包级清单包含范围声明不合法", stage="manifest")


def _parse_core_manifest(value: object) -> BundleFile:
    if not isinstance(value, dict) or set(value) != _CORE_MANIFEST_KEYS:
        raise BundleError(StorageState.UNKNOWN, "包级核心清单字段不符合契约", stage="manifest")
    if value["path"] != _CORE_MANIFEST_PATH:
        raise BundleError(StorageState.UNKNOWN, "核心清单路径不是固定安全位置", stage="path")
    size, digest = value["bytes"], value["sha256"]
    if type(size) is not int or size <= 0:
        raise BundleError(StorageState.UNKNOWN, "核心清单字节数不合法", stage="manifest")
    if not _is_sha256(digest):
        raise BundleError(StorageState.UNKNOWN, "核心清单 SHA-256 不合法", stage="manifest")
    return BundleFile(
        path=_CORE_MANIFEST_PATH,
        role="core_manifest",
        origin=_ORIGIN_CORE_MANIFEST,
        bytes=size,
        sha256=digest,
    )


def _parse_core_files(value: object) -> tuple[BundleFile, ...]:
    if not isinstance(value, list) or len(value) != len(_CORE_FILE_ROLES):
        raise BundleError(StorageState.UNKNOWN, "包级清单必须列出三个核心文件", stage="manifest")
    entries: list[BundleFile] = []
    for entry, (role, path) in zip(value, _CORE_FILE_ROLES, strict=True):
        item = _parse_file_entry(entry)
        expected_origin = _ORIGIN_DATABASE if role == "database" else _ORIGIN_MANIFEST
        if item.role != role or item.path != path or item.origin != expected_origin:
            raise BundleError(StorageState.UNKNOWN, "核心文件路径或角色不匹配", stage="path")
        entries.append(item)
    return tuple(entries)


def _parse_user_files(value: object) -> tuple[BundleFile, ...]:
    if not isinstance(value, list):
        raise BundleError(StorageState.UNKNOWN, "包级用户文件清单必须是列表", stage="manifest")
    entries: list[BundleFile] = []
    for entry in value:
        item = _parse_file_entry(entry, allow_empty=True)
        if not item.path.startswith(f"{USER_DIRECTORY}/") or item.path == f"{USER_DIRECTORY}/":
            raise BundleError(StorageState.UNKNOWN, "用户文件路径不在暂存目录内", stage="path")
        if item.origin != _ORIGIN_USER:
            raise BundleError(StorageState.UNKNOWN, "用户文件来源标记不合法", stage="manifest")
        relative = item.path[len(f"{USER_DIRECTORY}/") :]
        if item.role not in allowed_user_roles(relative):
            raise BundleError(StorageState.UNKNOWN, "用户文件角色与受控布局不匹配", stage="path")
        entries.append(item)
    return tuple(entries)


def _parse_file_entry(value: object, *, allow_empty: bool = False) -> BundleFile:
    if not isinstance(value, dict) or set(value) != _FILE_KEYS:
        raise BundleError(StorageState.UNKNOWN, "包级清单文件项字段不符合契约", stage="manifest")
    path = value["path"]
    _validate_relative_path(path)
    role = value["role"]
    if not isinstance(role, str) or not _ROLE_PATTERN.fullmatch(role):
        raise BundleError(StorageState.UNKNOWN, "包级清单文件角色不合法", stage="manifest")
    origin = value["origin"]
    if not isinstance(origin, str) or not origin:
        raise BundleError(StorageState.UNKNOWN, "包级清单文件来源标记不合法", stage="manifest")
    size = value["bytes"]
    if type(size) is not int or size < 0 or (size == 0 and not allow_empty):
        raise BundleError(StorageState.UNKNOWN, "包级清单字节数不合法", stage="manifest")
    digest = value["sha256"]
    if not _is_sha256(digest):
        raise BundleError(StorageState.UNKNOWN, "包级清单 SHA-256 不合法", stage="manifest")
    return BundleFile(path=path, role=role, origin=origin, bytes=size, sha256=digest)


def _parse_exclusions(value: object) -> tuple[BundleExclusion, ...]:
    if not isinstance(value, list):
        raise BundleError(StorageState.UNKNOWN, "包级排除清单必须是列表", stage="manifest")
    entries: list[BundleExclusion] = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != _EXCLUSION_KEYS:
            raise BundleError(StorageState.UNKNOWN, "包级排除项字段不符合契约", stage="manifest")
        role = entry["role"]
        path = entry["path"]
        reason = entry["reason"]
        category = entry["category"]
        if not isinstance(role, str) or not _ROLE_PATTERN.fullmatch(role):
            raise BundleError(StorageState.UNKNOWN, "包级排除项角色不合法", stage="manifest")
        _validate_relative_path(path)
        if not isinstance(reason, str) or not _ROLE_PATTERN.fullmatch(reason):
            raise BundleError(StorageState.UNKNOWN, "包级排除项原因不合法", stage="manifest")
        if category not in (CATEGORY_EXCLUDED, CATEGORY_DUPLICATE):
            raise BundleError(StorageState.UNKNOWN, "包级排除项分类不合法", stage="manifest")
        entries.append(BundleExclusion(role, path, reason, category))
    return tuple(entries)


def _parse_workspaces(value: object) -> tuple[WorkspaceLayout, ...]:
    try:
        return parse_workspace_layout(value)
    except ValueError:
        raise BundleError(
            StorageState.UNKNOWN, "包级工作区布局事实不符合契约", stage="manifest"
        ) from None


def _check_workspace_evidence(
    workspaces: tuple[WorkspaceLayout, ...],
    exclusions: tuple[BundleExclusion, ...],
    limitations: tuple[str, ...],
) -> None:
    problem = workspace_evidence_problem(
        workspaces,
        [(item.role, item.path, item.reason, item.category) for item in exclusions],
        limitations,
    )
    if problem is not None:
        raise BundleError(
            StorageState.UNKNOWN,
            "包级工作区布局事实与共享证据不一致",
            stage="manifest",
        )


def _parse_limitations(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise BundleError(StorageState.UNKNOWN, "包级限制清单必须是列表", stage="manifest")
    seen: set[str] = set()
    entries: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in _LIMITATIONS or item in seen:
            raise BundleError(StorageState.UNKNOWN, "包级限制项不合法", stage="manifest")
        seen.add(item)
        entries.append(item)
    return tuple(entries)


__all__ = [
    "BUNDLE_MANIFEST_NAME",
    "BUNDLE_SCOPE",
    "BUNDLE_VERSION",
    "BundleError",
    "BundleExclusion",
    "BundleFile",
    "BundleVersionError",
    "ProfileBundleManifest",
    "create_profile_bundle",
    "verify_profile_bundle",
]
