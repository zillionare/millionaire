"""Controlled staging of non-core user files for a future complete backup.

Given one explicit, stopped, paired v1 profile this module regenerates the
trusted read-only inventory (never a caller-supplied plan), refuses the whole
operation if anything is unresolved, and copies only the in-scope **non-core**
regular files into a brand-new private directory outside the source tree. It
returns stable backup-relative role/bytes/sha256 facts for a later manifest.

What is intentionally *not* done here:

- the SQLite database and both v1 manifests are **not** copied; the existing
  cold-snapshot / three-file ``profile_core`` contracts stay untouched;
- market data, rebuildable caches, logs, session secrets, locks and possible
  sidecars are excluded by the inventory and never staged;
- no manifest is written, so a failed or partial run can never be mistaken for
  a complete backup;
- empty directories are not recreated (and no directory metadata is preserved);
  any non-core tree that had a skipped empty directory — including a wholly
  empty tree root — is reported as an explicit limitation, and a shared
  workspace that the inventory de-duplicated is staged once under the owning
  role; both are reported, not silently treated as restore-ready;
- this is a stopped-profile read-only observation, not an online or adversarial
  concurrency-safe snapshot. Source files are bound by device/inode/size/mtime
  taken from the descriptor actually read, and every created directory is bound
  by device/inode. Ownership is re-checked one component at a time from the
  recorded root to the leaf for every write, read-back and cleanup, so a
  symlink or replacement anywhere in the ancestor chain stops access to the
  descendants; a filesystem without atomic snapshots is not claimed fully
  race-proof, and changes after the final check are out of scope;
- after the source re-check passes, the staged tree itself is verified: only
  directories proven owned are scanned, the directory/file set must exactly
  match what this run should have created, and every expected file is reopened
  and must still be the exact descriptor created with the planned bytes and
  SHA-256. Unexpected entries are refused without reading or removing them.

Errors and the public summary never echo absolute source paths or file
contents. Windows-interpretation ambiguity (``ntpath.isreserved`` device names
including superscript ``COM¹``/``LPT²`` and extension-wrapped forms, ``<>:"|?*``,
control characters, trailing dots/spaces, case collisions) is refused before any
target write rather than guessed at; source and target descriptors request
``O_BINARY`` where the platform defines it, but native Windows environments are
not claimed to be verified.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import StorageState
from quantide.migrations.backup_inventory import (
    CATEGORY_DUPLICATE,
    CATEGORY_EXCLUDED,
    CATEGORY_UNRESOLVED,
    INVENTORY_VERSION,
    REASON_MISSING,
    REASON_UNREACHABLE_PREFIX,
    BackupInventoryPlan,
    InventoryError,
    InventoryExclusion,
    _unsafe_ancestor,
    plan_profile_inventory,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.portable_paths import conflict_problem, path_problem

STAGE_VERSION = 1
STAGE_SCOPE = "user_files_stage"

CORE_ROLES = frozenset({"database", "config_manifest", "data_manifest"})

LIMITATION_EMPTY_DIRECTORIES = "empty_directories_not_preserved"
LIMITATION_SHARED_WORKSPACE = "shared_workspace_duplicate_roles"

_CHUNK = 1024 * 1024


class StagingError(StorageGateError):
    """A controlled user-file staging copy was refused."""


@dataclass(frozen=True)
class StagedFile:
    """One non-core file copied into the staging directory."""

    role: str
    relative_path: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class UserStagingResult:
    """Internal staging result; the absolute root stays off the summary."""

    root: Path
    files: tuple[StagedFile, ...]
    exclusions: tuple[InventoryExclusion, ...]
    limitations: tuple[str, ...]
    inventory_version: int = INVENTORY_VERSION

    def summary(self) -> dict[str, object]:
        """Return caller-facing facts without absolute paths or file contents."""
        return {
            "stage_version": STAGE_VERSION,
            "scope": STAGE_SCOPE,
            "inventory_version": self.inventory_version,
            "complete_backup": False,
            "restore_ready": False,
            "file_count": len(self.files),
            "bytes": sum(item.bytes for item in self.files),
            "files": [
                {
                    "role": item.role,
                    "path": item.relative_path,
                    "bytes": item.bytes,
                    "sha256": item.sha256,
                }
                for item in self.files
            ],
            "excluded": [
                {
                    "role": item.role,
                    "path": item.relative_path,
                    "reason": item.reason,
                }
                for item in self.exclusions
                if item.category == CATEGORY_EXCLUDED
            ],
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class _PlannedFile:
    role: str
    relative_path: str
    parts: tuple[str, ...]
    source: Path
    bytes: int
    sha256: str
    device: int
    inode: int
    mtime_ns: int


class _Created:
    """Tracks only the artifacts this run created, for safe cleanup.

    Files and directories are recorded with the device and inode observed at
    creation. Every later write, read-back and cleanup walks the recorded root
    to the leaf one component at a time, so a symlink or replacement anywhere in
    the ancestor chain stops inspection/deletion of the descendants. This is a
    point-in-time ownership check, not a claim of arbitrary race immunity.
    """

    def __init__(self) -> None:
        self.files: list[tuple[Path, int, int]] = []
        self.dirs: list[tuple[Path, int, int]] = []
        self._dirs: dict[Path, tuple[int, int]] = {}
        self._file_ids: dict[Path, tuple[int, int]] = {}
        self.root: Path | None = None

    def add_file(self, path: Path, device: int, inode: int) -> None:
        self.files.append((path, device, inode))
        self._file_ids[path] = (device, inode)

    def add_dir(self, path: Path, device: int, inode: int) -> None:
        self.dirs.append((path, device, inode))
        self._dirs[path] = (device, inode)

    def dir_identity(self, path: Path) -> tuple[int, int] | None:
        return self._dirs.get(path)

    def file_identity(self, path: Path) -> tuple[int, int] | None:
        return self._file_ids.get(path)


def stage_user_files(
    config_home: str | Path,
    data_home: str | Path,
    destination: str | Path,
) -> UserStagingResult:
    """Stage the planned non-core user files into one new private directory."""
    result, _created = _stage_with_ownership(config_home, data_home, destination)
    return result


def _stage_with_ownership(
    config_home: str | Path,
    data_home: str | Path,
    destination: str | Path,
) -> tuple[UserStagingResult, _Created]:
    """Stage user files and also return the ownership ledger for composition.

    The bundle assembler reuses the ledger so a later failure can clean exactly
    the staged artifacts it can prove it created. The public entry point above
    discards it.
    """
    plan = _plan(config_home, data_home)
    _require_complete(plan)
    planned = _plan_files(plan)
    root = _prepare_destination(destination, plan)
    created = _Created()
    try:
        _create_root(root, created)
        for item in planned:
            _ensure_parents(root, item.parts, created)
            _copy_one(item, root.joinpath(*item.parts), created)
        for item in planned:
            _verify_staged(root.joinpath(*item.parts), item, created)
        _recheck(config_home, data_home, plan)
        _verify_target_tree(root, planned, created)
    except BaseException:
        _cleanup(created)
        raise
    result = UserStagingResult(
        root=root,
        files=tuple(
            StagedFile(item.role, item.relative_path, item.bytes, item.sha256) for item in planned
        ),
        exclusions=plan.exclusions,
        limitations=_limitations(plan),
    )
    return result, created


def _plan(config_home: str | Path, data_home: str | Path) -> BackupInventoryPlan:
    try:
        return plan_profile_inventory(config_home, data_home)
    except InventoryError as error:
        raise StagingError(
            error.state, error.detail, stage="inventory", inspection=error.inspection
        ) from None


def _require_complete(plan: BackupInventoryPlan) -> None:
    if any(item.category == CATEGORY_UNRESOLVED for item in plan.exclusions):
        raise StagingError(StorageState.UNKNOWN, "清单包含未解析内容，拒绝暂存", stage="plan")


def _plan_files(plan: BackupInventoryPlan) -> list[_PlannedFile]:
    entries: list[_PlannedFile] = []
    for item in plan.items:
        if item.role in CORE_ROLES:
            continue
        for file in item.files:
            parts = _relative_parts(file.path)
            entries.append(
                _PlannedFile(
                    role=file.role,
                    relative_path=file.path,
                    parts=parts,
                    source=file.source,
                    bytes=file.bytes,
                    sha256=file.sha256,
                    device=file.device,
                    inode=file.inode,
                    mtime_ns=file.mtime_ns,
                )
            )
    entries.sort(key=lambda entry: (entry.relative_path, entry.role))
    _require_no_conflicts(entries)
    return entries


def _relative_parts(value: str) -> tuple[str, ...]:
    problem = path_problem(value)
    if problem == "invalid":
        raise StagingError(StorageState.UNKNOWN, "备份相对路径非法", stage="path")
    if problem == "absolute":
        raise StagingError(StorageState.UNKNOWN, "备份相对路径不能是绝对路径", stage="path")
    if problem == "component":
        raise StagingError(StorageState.UNKNOWN, "备份相对路径包含空或越界段", stage="path")
    if problem == "ambiguous":
        raise StagingError(
            StorageState.UNKNOWN, "备份相对路径含 Windows 歧义字符或保留名", stage="path"
        )
    return tuple(value.split("/"))


def _require_no_conflicts(entries: list[_PlannedFile]) -> None:
    problem = conflict_problem("/".join(entry.parts) for entry in entries)
    if problem == "case":
        raise StagingError(StorageState.UNKNOWN, "备份相对路径存在大小写冲突", stage="path")
    if problem == "alias":
        raise StagingError(
            StorageState.UNKNOWN,
            "备份相对路径存在同名或文件/目录类型冲突",
            stage="path",
        )


def _prepare_destination(destination: str | Path, plan: BackupInventoryPlan) -> Path:
    try:
        candidate = Path(destination).expanduser()
    except (RuntimeError, ValueError, OSError):
        raise StagingError(StorageState.UNKNOWN, "暂存目标路径非法", stage="path") from None
    if "\x00" in str(destination) or not candidate.is_absolute():
        raise StagingError(StorageState.UNKNOWN, "暂存目标必须是显式绝对路径", stage="path")
    if any(part == ".." for part in candidate.parts):
        raise StagingError(StorageState.UNKNOWN, "暂存目标不能包含 ..", stage="path")
    parent = candidate.parent
    ancestor = _unsafe_ancestor(parent)
    if ancestor not in {None, REASON_MISSING, REASON_UNREACHABLE_PREFIX}:
        raise StagingError(StorageState.UNKNOWN, "暂存目标的上级路径不安全", stage="path")
    if not parent.is_dir():
        raise StagingError(StorageState.UNKNOWN, "暂存目标的上级目录不存在或不是目录", stage="path")
    if os.path.lexists(candidate):
        raise StagingError(StorageState.UNKNOWN, "暂存目标已存在", stage="destination")
    try:
        external_runtime_path(candidate)
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        raise StagingError(
            StorageState.UNKNOWN, "暂存目标必须位于源码树之外", stage="path"
        ) from None
    for root in (plan.config_home, plan.data_home, *plan.workspace_roots):
        protected = root.resolve()
        if (
            resolved == protected
            or resolved.is_relative_to(protected)
            or protected.is_relative_to(resolved)
        ):
            raise StagingError(
                StorageState.UNKNOWN,
                "暂存目标不能与 profile 或用户工作区重叠",
                stage="destination",
            )
    return candidate


def _create_root(root: Path, created: _Created) -> None:
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        raise StagingError(StorageState.UNKNOWN, "暂存目标已存在", stage="destination") from None
    except OSError:
        raise StagingError(StorageState.UNKNOWN, "无法创建暂存目录", stage="destination") from None
    _record_dir(root, created)
    created.root = root


def _record_dir(path: Path, created: _Created) -> None:
    try:
        info = os.lstat(path)
    except OSError:
        raise StagingError(
            StorageState.UNKNOWN, "无法确认暂存目录身份", stage="destination"
        ) from None
    if not stat.S_ISDIR(info.st_mode):
        raise StagingError(StorageState.UNKNOWN, "暂存路径不是目录", stage="destination")
    created.add_dir(path, info.st_dev, info.st_ino)


def _dir_matches(path: Path, created: _Created) -> bool:
    expected = created.dir_identity(path)
    if expected is None:
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == expected


def _is_owned_dir_chain(path: Path, created: _Created) -> bool:
    """Return whether every component from the recorded root to ``path`` is ours.

    Each component is checked with ``lstat`` in order, so a symlink or a
    replaced directory at any level stops the walk instead of letting path
    resolution reach a matching inode deeper down.
    """
    root = created.root
    if root is None:
        return False
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    if not _dir_matches(current, created):
        return False
    for part in relative.parts:
        current = current / part
        if not _dir_matches(current, created):
            return False
    return True


def _require_owned_dir(path: Path, created: _Created, stage: str = "destination") -> None:
    if not _is_owned_dir_chain(path, created):
        raise StagingError(
            StorageState.UNKNOWN,
            "暂存目录路径失去归属或已被替换，拒绝继续",
            stage=stage,
        )


def _ensure_parents(root: Path, parts: tuple[str, ...], created: _Created) -> None:
    _require_owned_dir(root, created)
    current = root
    for part in parts[:-1]:
        current = current / part
        if created.dir_identity(current) is not None:
            _require_owned_dir(current, created)
            continue
        _require_owned_dir(current.parent, created)
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            raise StagingError(
                StorageState.UNKNOWN, "暂存目标出现同名路径", stage="destination"
            ) from None
        except OSError:
            raise StagingError(
                StorageState.UNKNOWN, "无法创建暂存子目录", stage="destination"
            ) from None
        _record_dir(current, created)


def _copy_one(item: _PlannedFile, target: Path, created: _Created) -> None:
    _require_owned_dir(target.parent, created)
    source_fd, info = _open_source(item.source)
    try:
        if (
            (info.st_dev, info.st_ino) != (item.device, item.inode)
            or info.st_size != item.bytes
            or info.st_mtime_ns != item.mtime_ns
        ):
            raise StagingError(StorageState.UNKNOWN, "来源文件身份与计划不一致", stage="source")
        target_fd = _open_target(target)
        try:
            target_info = os.fstat(target_fd)
            created.add_file(target, target_info.st_dev, target_info.st_ino)
            digest, total = _copy_stream(source_fd, target_fd)
        finally:
            os.close(target_fd)
    except StagingError:
        raise
    except (OSError, ValueError):
        raise StagingError(StorageState.UNKNOWN, "复制暂存文件失败", stage="copy") from None
    finally:
        os.close(source_fd)
    if total != item.bytes or digest != item.sha256:
        raise StagingError(StorageState.UNKNOWN, "暂存内容与计划不一致", stage="content")


def _open_source(path: Path) -> tuple[int, os.stat_result]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
    except (OSError, ValueError):
        raise StagingError(StorageState.UNKNOWN, "无法读取计划中的来源文件", stage="copy") from None
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise StagingError(StorageState.UNKNOWN, "来源不是普通文件", stage="copy") from None
    return descriptor, info


def _open_target(path: Path) -> int:
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        return os.open(path, flags, 0o600)
    except (OSError, ValueError):
        raise StagingError(StorageState.UNKNOWN, "无法创建暂存文件", stage="destination") from None


def _copy_stream(source_fd: int, target_fd: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(source_fd, _CHUNK)
        if not chunk:
            break
        total += len(chunk)
        digest.update(chunk)
        _write_all(target_fd, chunk)
    return digest.hexdigest(), total


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        view = view[written:]


def _verify_staged(path: Path, item: _PlannedFile, created: _Created) -> None:
    _require_owned_dir(path.parent, created)
    descriptor = _open_staged(path, created)
    try:
        digest, total = _hash_stream(descriptor)
    except OSError:
        raise StagingError(StorageState.UNKNOWN, "无法重读暂存文件", stage="verify") from None
    finally:
        os.close(descriptor)
    if total != item.bytes or digest != item.sha256:
        raise StagingError(StorageState.UNKNOWN, "暂存文件重读校验失败", stage="verify")


def _open_staged(path: Path, created: _Created, *, stage: str = "verify") -> int:
    """Open one staged file, confirming the fd is the exact file we created."""
    descriptor, info = _open_source(path)
    expected = created.file_identity(path)
    if expected is None or (info.st_dev, info.st_ino) != expected:
        os.close(descriptor)
        raise StagingError(StorageState.UNKNOWN, "暂存文件身份与本次创建不一致", stage=stage)
    return descriptor


def _hash_stream(descriptor: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(descriptor, _CHUNK)
        if not chunk:
            break
        total += len(chunk)
        digest.update(chunk)
    return digest.hexdigest(), total


def _recheck(config_home: str | Path, data_home: str | Path, plan: BackupInventoryPlan) -> None:
    after = _plan(config_home, data_home)
    if not after.coverage_complete or after.items != plan.items:
        raise StagingError(StorageState.UNKNOWN, "暂存期间来源清单发生变化", stage="recheck")


def _verify_target_tree(
    root: Path,
    planned: list[_PlannedFile],
    created: _Created,
) -> None:
    """Check the staged tree itself after the source re-check.

    Only directories proven owned from ``created.root`` are scanned. The set of
    directories and files must match what this run should have created; an
    unexpected entry is refused without reading its content or removing it.
    Every expected file is reopened and must still be the exact fd this run
    created, with the planned bytes and SHA-256.
    """
    expected_dirs: set[tuple[str, ...]] = set()
    expected_files: dict[tuple[str, ...], _ExpectedFile] = {}
    for item in planned:
        for index in range(1, len(item.parts)):
            expected_dirs.add(item.parts[:index])
        expected_files[item.parts] = _ExpectedFile(
            bytes=item.bytes, sha256=item.sha256, path=root.joinpath(*item.parts)
        )
    verify_owned_tree(root, expected_dirs, expected_files, created)


@dataclass(frozen=True)
class _ExpectedFile:
    bytes: int
    sha256: str
    path: Path


def verify_owned_tree(
    root: Path,
    expected_dirs: set[tuple[str, ...]],
    expected_files: dict[tuple[str, ...], _ExpectedFile],
    created: _Created,
    *,
    stage: str = "verify",
) -> None:
    """Require the owned target tree to match exactly the expected layout.

    Every directory is re-checked as owned from the recorded root before it is
    scanned. Missing, extra, linked or type-mismatched entries are refused; each
    expected file must reopen to the exact descriptor this run created and match
    the expected bytes and SHA-256. Unexpected entries are never read or
    removed.
    """
    _require_owned_dir(root, created, stage=stage)
    check = _TargetCheck(
        root=root,
        created=created,
        expected_dirs=expected_dirs,
        expected_files=expected_files,
        stage=stage,
    )
    check.scan(())
    if check.seen_dirs != expected_dirs or check.seen_files != set(expected_files):
        raise StagingError(StorageState.UNKNOWN, "暂存目标与计划不一致", stage=stage)


@dataclass
class _TargetCheck:
    root: Path
    created: _Created
    expected_dirs: set[tuple[str, ...]]
    expected_files: dict[tuple[str, ...], _ExpectedFile]
    stage: str = "verify"
    seen_dirs: set[tuple[str, ...]] = field(default_factory=set)
    seen_files: set[tuple[str, ...]] = field(default_factory=set)

    def scan(self, relative: tuple[str, ...]) -> None:
        directory = self.root.joinpath(*relative) if relative else self.root
        _require_owned_dir(directory, self.created, stage=self.stage)
        for name, symlink, is_dir, is_file in _scandir_types(directory):
            self._handle(relative, name, symlink, is_dir, is_file)

    def _handle(
        self,
        relative: tuple[str, ...],
        name: str,
        symlink: bool,
        is_dir: bool,
        is_file: bool,
    ) -> None:
        child = relative + (name,)
        if symlink:
            raise StagingError(StorageState.UNKNOWN, "暂存目标出现链接", stage=self.stage)
        if child in self.expected_dirs:
            if not is_dir:
                raise StagingError(StorageState.UNKNOWN, "暂存目标目录类型不符", stage=self.stage)
            self.seen_dirs.add(child)
            self.scan(child)
        elif child in self.expected_files:
            if not is_file:
                raise StagingError(StorageState.UNKNOWN, "暂存目标文件类型不符", stage=self.stage)
            _verify_target_file(
                self.root.joinpath(*child),
                self.expected_files[child],
                self.created,
                stage=self.stage,
            )
            self.seen_files.add(child)
        else:
            raise StagingError(StorageState.UNKNOWN, "暂存目标包含计划外内容", stage=self.stage)


def _scandir_types(directory: Path) -> list[tuple[str, bool, bool, bool]]:
    try:
        with os.scandir(directory) as iterator:
            return sorted(
                (
                    entry.name,
                    entry.is_symlink(),
                    entry.is_dir(follow_symlinks=False),
                    entry.is_file(follow_symlinks=False),
                )
                for entry in iterator
            )
    except OSError:
        raise StagingError(StorageState.UNKNOWN, "无法读取暂存目标目录", stage="verify") from None


def _verify_target_file(
    path: Path, item: _ExpectedFile, created: _Created, *, stage: str = "verify"
) -> None:
    descriptor = _open_staged(path, created, stage=stage)
    try:
        digest, total = _hash_stream(descriptor)
    except OSError:
        raise StagingError(StorageState.UNKNOWN, "无法重读暂存目标文件", stage=stage) from None
    finally:
        os.close(descriptor)
    if total != item.bytes or digest != item.sha256:
        raise StagingError(StorageState.UNKNOWN, "暂存目标文件内容与计划不一致", stage=stage)


def _limitations(plan: BackupInventoryPlan) -> tuple[str, ...]:
    values: list[str] = []
    if any(item.category == CATEGORY_DUPLICATE for item in plan.exclusions):
        values.append(LIMITATION_SHARED_WORKSPACE)
    # Any non-core tree with a directory that had no staged file beneath it is
    # omitted: st is file-only, so directory metadata / empty subtrees are not
    # preserved. Report the limitation whenever at least one such directory was
    # skipped, including a completely empty tree root.
    if any(
        item.role not in CORE_ROLES
        and item.kind == "tree"
        and (item.empty_directories > 0 or not item.files)
        for item in plan.items
    ):
        values.append(LIMITATION_EMPTY_DIRECTORIES)
    return tuple(values)


def _cleanup(created: _Created) -> None:
    for path, device, inode in reversed(created.files):
        _remove_owned_file(path, device, inode, created)
    for directory, device, inode in reversed(created.dirs):
        _remove_owned_dir(directory, device, inode, created)


def _remove_owned_file(path: Path, device: int, inode: int, created: _Created) -> None:
    # Refuse to reach the leaf through a lost or replaced ancestor: only a
    # fully owned chain may be inspected for deletion.
    if not _is_owned_dir_chain(path.parent, created):
        return
    try:
        info = os.lstat(path)
    except OSError:
        return
    if stat.S_ISREG(info.st_mode) and info.st_dev == device and info.st_ino == inode:
        try:
            os.unlink(path)
        except OSError:
            pass


def _remove_owned_dir(directory: Path, device: int, inode: int, created: _Created) -> None:
    if directory != created.root and not _is_owned_dir_chain(directory.parent, created):
        return
    try:
        info = os.lstat(directory)
    except OSError:
        return
    if stat.S_ISDIR(info.st_mode) and info.st_dev == device and info.st_ino == inode:
        try:
            os.rmdir(directory)
        except OSError:
            pass


__all__ = [
    "StagedFile",
    "StagingError",
    "UserStagingResult",
    "stage_user_files",
]
