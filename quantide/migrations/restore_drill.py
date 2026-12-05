"""Internal restore rehearsal for one verified candidate profile bundle.

This is **not** a production ``restore``/``apply`` command and it never treats a
candidate bundle as an authorization to touch the original profile. It takes one
bundle that :func:`quantide.migrations.backup_bundle.verify_profile_bundle` fully
re-verifies and one explicit, brand-new, private sandbox outside the source tree,
then rebuilds a live profile *inside that sandbox only*:

- the SQLite snapshot and both original, paired manifests become the sandbox
  ``config/`` and ``data/`` roots;
- controlled non-core user facts are mapped into the sandbox ``config/`` or the
  sandbox ``factors/`` / ``strategies/`` workspaces by their trusted role/layout;
- only the restored SQLite row is updated: a non-empty ``app_home`` points at the
  sandbox data root. Per workspace, a controlled layout fact recorded by the
  writer (implicit default, explicit local default, explicit external root or
  shared ownership) is cross-checked against the verified SQLite emptiness, the
  declared role/file layout and the shared exclusion/limitation evidence. An
  implicit default stays empty; an explicit local default points at
  ``<sandbox>/config/<name>``; an explicit external root points at
  ``<sandbox>/<name>`` while any same-named local copy is kept as a retained
  copy. An empty external root is still recreated as an existing empty root.
  The original bundle and any original profile path are never modified or
  probed.

The bundle format carries those layout facts as version 3. A bundle from an
earlier writer, or one that drops or contradicts the facts, is refused at the
manifest/layout stage instead of guessed. An unsigned bundle does not prove the
historical host state; this rehearsal only rebuilds the effective workspace
roots and does not claim to preserve every nested empty directory or metadata.

A bundle also records one controlled profile-root layout fact: ``same_directory``
means the original config home and data home were the same directory, so the
rehearsal creates one sandbox ``profile/`` root that is both the config and data
home; ``separate`` keeps the two ``config/`` and ``data/`` roots. For a same-root
profile the restored ``app_home`` may stay empty and is then located from the
co-located data manifest, never from a default market-data directory; the
rehearsal proves this with the real startup guard.

Shared restore is accepted only when the bundle also carries the writer's
controlled duplicate evidence: the shared limitation plus one
``duplicate_source`` exclusion for ``user-files/strategies``, factor owns the
active files, both stored settings are non-empty and byte-equal, and the layout
facts say factor is external and strategy is shared. That root becomes one new
sandbox ``factors`` directory and both settings persist to it; same-named
``_local`` retained copies stay in ``config/factors`` and ``config/strategies``
without occupying the active root. An empty shared root is recreated as one
empty active root. Different stored strings are never assumed to be equivalent
platform aliases, and contradictory or unprovable evidence is refused with a
controlled error instead of guessing or silently dropping facts.
Known limitations such as unpreserved empty directories are carried into the
result, not treated as restored.

The final check re-reads the restored SQLite row and verifies the active business
files from those effective directories, not merely that same-named bytes exist
somewhere in the sandbox.

``complete_backup`` and ``restore_ready`` remain false: a successful rehearsal
only proves the candidate could be reconstructed in a disposable sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import StorageState
from quantide.migrations.backup_bundle import (
    LAYOUT_SAME_DIRECTORY,
    BundleFile,
    ProfileBundleManifest,
    verify_profile_bundle,
)
from quantide.migrations.backup_inventory import (
    WORKSPACE_EXTERNAL,
    WORKSPACE_IMPLICIT,
    WORKSPACE_LOCAL,
    WORKSPACE_SHARED,
    _unsafe_ancestor,
)
from quantide.migrations.initialize import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
)
from quantide.migrations.profile import require_current_profile
from quantide.migrations.restore_workspaces import (
    RestoreDrillError,
    WorkspacePlan,
    plan_workspaces,
    workspace_value,
)
from quantide.migrations.user_staging import (
    LIMITATION_SHARED_WORKSPACE,
    _cleanup,
    _Created,
    _is_owned_dir_chain,
)

RESTORE_SCOPE = "profile_bundle_restore_rehearsal"
CORE_DIRECTORY = "profile_core"
USER_DIRECTORY = "user_files"
CONFIG_DIRECTORY = "config"
DATA_DIRECTORY = "data"
SAME_PROFILE_DIRECTORY = "profile"
FACTOR_DIRECTORY = "factors"
STRATEGY_DIRECTORY = "strategies"
_EXTERNAL_FACTORS = f"{USER_DIRECTORY}/user-files/{FACTOR_DIRECTORY}/"
_EXTERNAL_STRATEGIES = f"{USER_DIRECTORY}/user-files/{STRATEGY_DIRECTORY}/"
_CONFIG_PREFIX = f"{USER_DIRECTORY}/{CONFIG_DIRECTORY}/"
_DUPLICATE_STRATEGIES = f"user-files/{STRATEGY_DIRECTORY}"
_DUPLICATE_REASON = "duplicate_source"
_CHUNK = 1024 * 1024
_SOURCE_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


@dataclass(frozen=True)
class RestoredProfile:
    """Caller-facing facts for one sandbox rehearsal; absolute paths stay local."""

    sandbox: Path
    config_home: Path
    data_home: Path
    factor_dir: str
    strategy_dir: str
    app_home: str
    profile_id: str
    files: tuple[BundleFile, ...]
    limitations: tuple[str, ...]

    def summary(self) -> dict[str, object]:
        return {
            "scope": RESTORE_SCOPE,
            "complete_backup": False,
            "restore_ready": False,
            "files": len(self.files),
            "limitations": list(self.limitations),
            "profile_id": self.profile_id,
        }


@dataclass(frozen=True)
class RestoreOwnership:
    """Private creation receipt for one rebuilt sandbox.

    Captured from the writer's own ``_Created`` ledger at the moment of
    creation, never derived from the finished path or from copyable metadata.
    ``chain`` lists the sandbox root through the profile root, each with the
    device and inode observed by ``mkdir``. A caller can re-check that the
    directories it is about to trust are still the exact objects this run
    created.
    """

    root: Path
    config_home: Path
    data_home: Path
    root_identity: tuple[int, int]
    config_identity: tuple[int, int]
    data_identity: tuple[int, int]
    chain: tuple[tuple[Path, int, int], ...]


def _restore_with_ownership(
    bundle_root: str | Path, sandbox: str | Path
) -> tuple[RestoredProfile, RestoreOwnership]:
    """Rebuild one candidate and return the writer's private ownership receipt."""
    bundle = verify_profile_bundle(bundle_root)
    _require_supported_scope(bundle)
    root = _sandbox_target(sandbox, bundle.root)
    profile_id = bundle_profile_id(bundle)
    created = _Created()
    try:
        _create_root(root, created)
        if bundle.profile_layout == LAYOUT_SAME_DIRECTORY:
            config_home = root / SAME_PROFILE_DIRECTORY
            data_home = config_home
        else:
            config_home = root / CONFIG_DIRECTORY
            data_home = root / DATA_DIRECTORY
        _make_dir(config_home, root, created)
        _make_dir(data_home, root, created)
        _copy_core(bundle, config_home, data_home, root, created)
        settings = _read_settings(config_home / DATABASE_FILE_NAME, created)
        plans = _plan_and_prepare_workspaces(bundle, settings, config_home, root, created)
        _copy_user_files(bundle, config_home, root, created)
        _write_settings(
            config_home / DATABASE_FILE_NAME,
            data_home,
            plans,
            settings,
            created,
        )
        _require_restored_profile(config_home, data_home, profile_id, created)
        if bundle.profile_layout == LAYOUT_SAME_DIRECTORY:
            _require_same_directory_startup(config_home, data_home, created)
        _require_restored_files(bundle, config_home, root, created)
        restored = _require_restored_settings(
            plans, settings, config_home, data_home, root, created
        )
        _require_no_sidecars(config_home, created)
        ownership = _ownership_receipt(created, root, config_home, data_home)
        profile = RestoredProfile(
            sandbox=root,
            config_home=config_home,
            data_home=data_home,
            factor_dir=restored[1],
            strategy_dir=restored[2],
            app_home=restored[0],
            profile_id=profile_id,
            files=bundle.core_files + bundle.user_files,
            limitations=bundle.limitations,
        )
        return profile, ownership
    except BaseException:
        _cleanup(created)
        raise


def restore_candidate_bundle(bundle_root: str | Path, sandbox: str | Path) -> RestoredProfile:
    """Reconstruct one verified candidate into a brand-new private sandbox.

    The public contract is unchanged: only the caller-facing profile is
    returned. The writer's private creation receipt stays internal; callers that
    must prove the tree is still the one this run created use
    :func:`_restore_with_ownership`.
    """
    profile, _ownership = _restore_with_ownership(bundle_root, sandbox)
    return profile


def _ownership_receipt(
    created: _Created, root: Path, config_home: Path, data_home: Path
) -> RestoreOwnership:
    """Capture creation identities from the writer's own ledger, not the path."""
    root_identity = created.dir_identity(root)
    config_identity = created.dir_identity(config_home)
    data_identity = created.dir_identity(data_home)
    if root_identity is None or config_identity is None or data_identity is None:
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复目录创建回执缺失", stage="destination")
    if not _is_owned_dir_chain(config_home, created):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复目录链失去归属", stage="destination")
    chain: list[tuple[Path, int, int]] = [(root, *root_identity)]
    try:
        relative = config_home.relative_to(root)
    except ValueError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复目录越出沙箱", stage="destination"
        ) from None
    current = root
    for part in relative.parts:
        current = current / part
        identity = created.dir_identity(current)
        if identity is None:
            raise RestoreDrillError(
                StorageState.UNKNOWN, "恢复目录链缺少创建身份", stage="destination"
            )
        chain.append((current, *identity))
    return RestoreOwnership(
        root=root,
        config_home=config_home,
        data_home=data_home,
        root_identity=root_identity,
        config_identity=config_identity,
        data_identity=data_identity,
        chain=tuple(chain),
    )


def _ownership_intact(ownership: RestoreOwnership) -> bool:
    """Re-check the receipt against the live directories without reading content."""
    observed = (
        (ownership.root, ownership.root_identity),
        (ownership.config_home, ownership.config_identity),
        (ownership.data_home, ownership.data_identity),
    )
    for path, expected in observed:
        try:
            info = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if (info.st_dev, info.st_ino) != expected:
            return False
    for path, device, inode in ownership.chain:
        try:
            info = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if (info.st_dev, info.st_ino) != (device, inode):
            return False
    return True


def bundle_profile_id(bundle: ProfileBundleManifest) -> str:
    """Return the paired profile id read from the bundle's data manifest."""
    path = bundle.root / CORE_DIRECTORY / DATA_MANIFEST_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    value = payload.get("profile_id") if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "候选包数据清单缺少 profile 标识", stage="bundle"
        )
    return value


def _require_supported_scope(bundle: ProfileBundleManifest) -> None:
    """Refuse layouts this slice cannot reconstruct from offline evidence.

    A shared workspace is accepted only when the bundle carries exactly the
    writer's controlled duplicate evidence: the shared limitation plus one
    ``duplicate_source`` exclusion for ``user-files/strategies`` (factor is the
    retaining owner, strategy the duplicate). Anything else is refused rather
    than guessed.
    """
    duplicates = [item for item in bundle.exclusions if item.category == "duplicate"]
    shared = LIMITATION_SHARED_WORKSPACE in bundle.limitations
    if not shared and not duplicates:
        return
    if not shared or len(duplicates) != 1:
        raise RestoreDrillError(StorageState.UNKNOWN, "共享工作区证据不完整", stage="layout")
    duplicate = duplicates[0]
    if (
        duplicate.role,
        duplicate.path,
        duplicate.reason,
    ) != ("user_strategies", _DUPLICATE_STRATEGIES, _DUPLICATE_REASON):
        raise RestoreDrillError(StorageState.UNKNOWN, "共享工作区去重来源不受支持", stage="layout")


def _sandbox_target(value: str | Path, bundle_root: Path) -> Path:
    """Validate the literal sandbox path before any write.

    Mirrors the writer's destination check: explicit absolute path, no ``..``,
    no user-created symlink or missing/non-directory ancestor (only the trusted
    platform aliases ``/tmp``/``/var``/``/etc``/``/home`` may be ancestors), and
    no existing target or bundle overlap. The path is returned as written (not
    ``resolve()``-d), so a parent alias cannot silently redirect the write.
    """
    try:
        candidate = Path(value).expanduser()
    except (RuntimeError, ValueError, OSError):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复沙箱路径非法", stage="path") from None
    if "\x00" in str(value) or not candidate.is_absolute():
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复沙箱必须是显式绝对路径", stage="path")
    if any(part == ".." for part in candidate.parts):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复沙箱不能包含 ..", stage="path")
    parent = candidate.parent
    if _unsafe_ancestor(parent) is not None:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复沙箱的上级路径不安全或含链接", stage="destination"
        )
    if not parent.is_dir():
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复沙箱的父目录不存在", stage="destination")
    if os.path.lexists(candidate):
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复沙箱已存在，拒绝覆盖", stage="destination"
        )
    try:
        external_runtime_path(candidate)
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复沙箱必须位于源码树之外", stage="destination"
        ) from None
    if (
        resolved == bundle_root
        or resolved.is_relative_to(bundle_root)
        or bundle_root.is_relative_to(resolved)
    ):
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复沙箱不能与候选包重叠", stage="destination"
        )
    return candidate


def _create_root(root: Path, created: _Created) -> None:
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复沙箱已存在，拒绝覆盖", stage="destination"
        ) from None
    except OSError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法创建恢复沙箱", stage="destination"
        ) from None
    _record_dir(root, created)


def _record_dir(path: Path, created: _Created) -> None:
    try:
        info = os.lstat(path)
    except OSError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法确认恢复目录身份", stage="destination"
        ) from None
    if not stat.S_ISDIR(info.st_mode):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复路径不是目录", stage="destination")
    created.add_dir(path, info.st_dev, info.st_ino)
    if created.root is None:
        created.root = path


def _make_dir(path: Path, root: Path, created: _Created) -> None:
    """Create one sandbox directory, re-checking ownership one component at a time."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复目录越出沙箱", stage="path") from None
    current = root
    if not _is_owned_dir_chain(current, created):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复根目录失去归属", stage="destination")
    for part in relative.parts:
        current = current / part
        if created.dir_identity(current) is not None:
            if not _is_owned_dir_chain(current, created):
                raise RestoreDrillError(
                    StorageState.UNKNOWN, "恢复目录失去归属", stage="destination"
                )
            continue
        if os.path.lexists(current):
            raise RestoreDrillError(
                StorageState.UNKNOWN, "恢复目录已存在，拒绝覆盖", stage="destination"
            )
        try:
            os.mkdir(current, 0o700)
        except OSError:
            raise RestoreDrillError(
                StorageState.UNKNOWN, "无法创建恢复目录", stage="destination"
            ) from None
        _record_dir(current, created)


def _read_settings(database: Path, created: _Created) -> tuple[str, str, str]:
    # Open read-only and only after re-proving this run's ownership chain, so a
    # missing/swapped database is refused instead of silently creating an empty
    # SQLite file at the target path.
    _require_owned_dir(database.parent, created)
    _require_owned_file(database, created)
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
            row = connection.execute(
                "SELECT app_home, factor_dir, strategy_dir FROM app_state WHERE id = 1"
            ).fetchone()
    except (sqlite3.Error, OSError, ValueError):
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法读取恢复数据库的配置行", stage="database"
        ) from None
    if row is None:
        return "", "", ""
    return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""))


def _require_owned_dir(path: Path, created: _Created) -> None:
    if not _is_owned_dir_chain(path, created):
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复目录失去归属或已被替换", stage="destination"
        )


def _require_owned_file(path: Path, created: _Created, stage: str = "database") -> None:
    if not _file_still_owned(path, created):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复文件失去归属或已被替换", stage=stage)


def _plan_and_prepare_workspaces(
    bundle: ProfileBundleManifest,
    settings: tuple[str, str, str],
    config_home: Path,
    root: Path,
    created: _Created,
) -> tuple[WorkspacePlan, ...]:
    """Plan workspace roots from verified layout facts, then create their dirs."""
    plans = plan_workspaces(bundle, settings, config_home, root)
    for plan in plans:
        if plan.kind in (WORKSPACE_LOCAL, WORKSPACE_EXTERNAL, WORKSPACE_SHARED):
            if plan.effective is None:
                raise RestoreDrillError(StorageState.UNKNOWN, "工作区有效目录缺失", stage="layout")
            _make_dir(plan.effective, root, created)
    return plans


def _copy_core(
    bundle: ProfileBundleManifest,
    config_home: Path,
    data_home: Path,
    root: Path,
    created: _Created,
) -> None:
    destination = {
        "database": config_home / DATABASE_FILE_NAME,
        "config_manifest": config_home / CONFIG_MANIFEST_NAME,
        "data_manifest": data_home / DATA_MANIFEST_NAME,
    }
    for item in bundle.core_files:
        target = destination.get(item.role)
        if target is None:
            raise RestoreDrillError(StorageState.UNKNOWN, "候选包核心角色不受支持", stage="layout")
        _make_dir(target.parent, root, created)
        _copy_verified(bundle.root / item.path, target, item, created)


def _copy_user_files(
    bundle: ProfileBundleManifest,
    config_home: Path,
    root: Path,
    created: _Created,
) -> None:
    for item in bundle.user_files:
        target = _user_target(item, config_home, root)
        _make_dir(target.parent, root, created)
        _copy_verified(bundle.root / item.path, target, item, created)


def _user_target(item: BundleFile, config_home: Path, root: Path) -> Path:
    """Map one declared user file to its sandbox target by trusted role/layout."""
    relative = item.path[len(f"{USER_DIRECTORY}/") :]
    if item.path.startswith(_CONFIG_PREFIX):
        return config_home / relative[len(f"{CONFIG_DIRECTORY}/") :]
    if item.path.startswith(_EXTERNAL_FACTORS):
        return root / FACTOR_DIRECTORY / relative[len(f"user-files/{FACTOR_DIRECTORY}/") :]
    if item.path.startswith(_EXTERNAL_STRATEGIES):
        return root / STRATEGY_DIRECTORY / relative[len(f"user-files/{STRATEGY_DIRECTORY}/") :]
    raise RestoreDrillError(StorageState.UNKNOWN, "候选包包含首片未实现的用户布局", stage="layout")


def _copy_verified(source: Path, target: Path, declared: BundleFile, created: _Created) -> None:
    flags = _SOURCE_FLAGS
    try:
        source_fd = os.open(source, flags)
    except OSError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法读取候选包文件", stage="bundle"
        ) from None
    try:
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode):
            raise RestoreDrillError(StorageState.UNKNOWN, "候选包文件不是普通文件", stage="bundle")
        _write_new_file(source_fd, target, declared, created)
    finally:
        os.close(source_fd)


def _write_new_file(source_fd: int, target: Path, declared: BundleFile, created: _Created) -> None:
    """Create ``target``, bind its identity, then stream and verify the content.

    The fd identity is recorded from the actual ``os.open`` creation (before the
    first write), so a failed copy still leaves a provably-owned artifact that
    cleanup may remove; a file swapped in later keeps a different identity and is
    preserved. All read/write/fsync errors are turned into a controlled
    :class:`RestoreDrillError`; no raw ``OSError`` escapes.
    """
    _require_owned_dir(target.parent, created)
    target_fd = _open_new_file(target)
    try:
        info = _created_identity(target_fd)
        created.add_file(target, info.st_dev, info.st_ino)
        digest = hashlib.sha256()
        total = 0
        try:
            while chunk := os.read(source_fd, _CHUNK):
                _write_all(target_fd, chunk)
                digest.update(chunk)
                total += len(chunk)
            os.fsync(target_fd)
        except OSError:
            raise RestoreDrillError(
                StorageState.UNKNOWN, "写入恢复文件失败", stage="copy"
            ) from None
    finally:
        os.close(target_fd)
    if total != declared.bytes or digest.hexdigest() != declared.sha256:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "候选包文件在恢复时内容不一致", stage="content"
        )
    if not _file_still_owned(target, created):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复文件在写入后被替换", stage="verify")


def _file_still_owned(path: Path, created: _Created) -> bool:
    if not _is_owned_dir_chain(path.parent, created):
        return False
    expected = created.file_identity(path)
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        expected is not None
        and stat.S_ISREG(info.st_mode)
        and (info.st_dev, info.st_ino) == expected
    )


def _open_new_file(target: Path) -> int:
    try:
        return os.open(
            target,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0),
            0o600,
        )
    except FileExistsError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复目标文件已存在，拒绝覆盖", stage="destination"
        ) from None
    except OSError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法创建恢复目标文件", stage="destination"
        ) from None


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        view = view[written:]


def _created_identity(descriptor: int) -> os.stat_result:
    """Bind the identity of a file this run just created via ``O_EXCL``.

    The identity comes from ``fstat`` on the creation descriptor itself (not a
    later path lookup), so cleanup can only ever target the exact file this run
    opened. The caller re-proves the directory chain before opening, so a
    swapped ancestor stops the write instead of landing somewhere else.
    """
    try:
        info = os.fstat(descriptor)
    except OSError:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法确认恢复文件身份", stage="destination"
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复目标不是普通文件", stage="destination")
    return info


def _write_settings(
    database: Path,
    data_home: Path,
    plans: tuple[WorkspacePlan, ...],
    settings: tuple[str, str, str],
    created: _Created,
) -> None:
    app_home = settings[0]
    values = (
        str(data_home) if app_home.strip() else "",
        workspace_value(plans[0]),
        workspace_value(plans[1]),
    )
    _require_owned_dir(database.parent, created)
    _require_owned_file(database, created)
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True)) as connection:
            connection.execute(
                "UPDATE app_state SET app_home = ?, factor_dir = ?, strategy_dir = ? WHERE id = 1",
                values,
            )
            connection.commit()
    except (sqlite3.Error, OSError, ValueError):
        raise RestoreDrillError(
            StorageState.UNKNOWN, "无法重定位恢复数据库配置行", stage="database"
        ) from None
    _require_owned_file(database, created, stage="verify")


def _require_restored_profile(
    config_home: Path, data_home: Path, profile_id: str, created: _Created
) -> None:
    database = config_home / DATABASE_FILE_NAME
    _require_owned_dir(config_home, created)
    _require_owned_dir(data_home, created)
    _require_owned_file(database, created, stage="verify")
    inspection = require_current_profile(
        database,
        config_manifest_path=config_home / CONFIG_MANIFEST_NAME,
        data_manifest_path=data_home / DATA_MANIFEST_NAME,
        config_dir=config_home,
        data_home=data_home,
    )
    if inspection.state is not StorageState.CURRENT:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复后的 profile 不是 CURRENT", stage="verify"
        )
    if profile_id != _restored_profile_id(config_home, data_home, created):
        raise RestoreDrillError(StorageState.UNKNOWN, "恢复后的 profile 配对不一致", stage="verify")


def _require_same_directory_startup(config_home: Path, data_home: Path, created: _Created) -> None:
    """Prove a restored same-root profile is discoverable by the real guard.

    Only the sandbox config home is supplied. The guard must locate the same
    data root from the persisted row or the co-located data manifest and return
    a strict ``CURRENT`` profile, so an empty ``app_home`` can never silently
    fall through to a default market-data directory.
    """
    from quantide.migrations.startup import (
        StartupStorageError,
        inspect_startup_profile,
    )

    _require_owned_dir(config_home, created)
    try:
        profile = inspect_startup_profile(config_home)
    except (StartupStorageError, OSError, ValueError):
        raise RestoreDrillError(
            StorageState.UNKNOWN,
            "同根恢复后的 profile 无法被启动守卫定位",
            stage="verify",
        ) from None
    inspection = profile.inspection
    if (
        profile.fresh
        or profile.data_home != data_home
        or inspection is None
        or inspection.state is not StorageState.CURRENT
    ):
        raise RestoreDrillError(
            StorageState.UNKNOWN,
            "同根恢复后的 profile 与启动定位不一致",
            stage="verify",
        )


def _require_restored_settings(
    plans: tuple[WorkspacePlan, ...],
    original: tuple[str, str, str],
    config_home: Path,
    data_home: Path,
    root: Path,
    created: _Created,
) -> tuple[str, str, str]:
    """Read back the actual restored row and verify files via those effective dirs."""
    app_home, factor, strategy = _read_settings(config_home / DATABASE_FILE_NAME, created)
    for plan, value in zip(plans, (factor, strategy), strict=True):
        _require_workspace_setting(plan, value, config_home, root, created)
    if any(plan.kind == WORKSPACE_SHARED for plan in plans) and factor != strategy:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "共享工作区两项设置未指向同一目录", stage="verify"
        )
    expected_app_home = str(data_home) if original[0].strip() else ""
    if app_home != expected_app_home:
        raise RestoreDrillError(
            StorageState.UNKNOWN, "恢复数据库 app_home 不在沙箱 data", stage="verify"
        )
    return app_home, factor, strategy


def _require_workspace_setting(
    plan: WorkspacePlan,
    value: str,
    config_home: Path,
    root: Path,
    created: _Created,
) -> None:
    """Verify one read-back workspace value and its files at that effective root."""
    if value != workspace_value(plan):
        raise RestoreDrillError(
            StorageState.UNKNOWN,
            "恢复数据库工作区设置与布局决策不一致",
            stage="verify",
        )
    if plan.kind == WORKSPACE_IMPLICIT:
        if not plan.active_local:
            return
        effective = config_home / plan.name
    else:
        effective = Path(value)
        if not effective.is_relative_to(root) or not effective.is_dir():
            raise RestoreDrillError(
                StorageState.UNKNOWN,
                "恢复数据库工作区目录不在沙箱内或缺失",
                stage="verify",
            )
    _require_owned_dir(effective, created)
    _require_business_files(plan, effective, created)
    if plan.kind in (WORKSPACE_EXTERNAL, WORKSPACE_SHARED) and plan.retained_local:
        _require_retained_files(plan, config_home / plan.name, created)


def _require_business_files(plan: WorkspacePlan, effective: Path, created: _Created) -> None:
    """Verify the active business files exist *under the effective directory*."""
    if plan.kind == WORKSPACE_EXTERNAL:
        items, prefix = plan.active_external, plan.external_prefix
    else:
        items, prefix = plan.active_local, plan.local_prefix
    for item in items:
        relative = item.path[len(prefix) :]
        target = effective.joinpath(*relative.split("/"))
        _require_owned_file(target, created, stage="verify")
        if not _matches(target, item, created):
            raise RestoreDrillError(
                StorageState.UNKNOWN,
                "有效工作区中的业务文件与声明不一致",
                stage="verify",
            )


def _require_retained_files(plan: WorkspacePlan, local_root: Path, created: _Created) -> None:
    """Verify the retained local copy is still present alongside an external root."""
    for item in plan.retained_local:
        relative = item.path[len(plan.local_prefix) :]
        target = local_root.joinpath(*relative.split("/"))
        _require_owned_file(target, created, stage="verify")
        if not _matches(target, item, created):
            raise RestoreDrillError(
                StorageState.UNKNOWN, "保留的本地副本与声明不一致", stage="verify"
            )


def _restored_profile_id(config_home: Path, data_home: Path, created: _Created) -> str:
    config_path = config_home / CONFIG_MANIFEST_NAME
    data_path = data_home / DATA_MANIFEST_NAME
    _require_owned_file(config_path, created, stage="verify")
    _require_owned_file(data_path, created, stage="verify")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        data = json.loads(data_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(config, dict) or not isinstance(data, dict):
        return ""
    if config.get("profile_id") != data.get("profile_id"):
        return ""
    return str(config.get("profile_id") or "")


def _require_restored_files(
    bundle: ProfileBundleManifest, config_home: Path, root: Path, created: _Created
) -> None:
    for item in bundle.user_files:
        target = _user_target(item, config_home, root)
        _require_owned_file(target, created, stage="verify")
        if not _matches(target, item, created):
            raise RestoreDrillError(
                StorageState.UNKNOWN, "恢复后的用户文件与声明不一致", stage="verify"
            )


def _matches(path: Path, declared: BundleFile, created: _Created) -> bool:
    """Hash through a no-follow descriptor bound to this run's recorded inode."""
    expected = created.file_identity(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except (OSError, ValueError):
        return False
    try:
        info = os.fstat(descriptor)
        if (
            expected is None
            or not stat.S_ISREG(info.st_mode)
            or (info.st_dev, info.st_ino) != expected
            or info.st_size != declared.bytes
        ):
            return False
        digest = hashlib.sha256()
        while chunk := os.read(descriptor, _CHUNK):
            digest.update(chunk)
    except OSError:
        return False
    finally:
        os.close(descriptor)
    return digest.hexdigest() == declared.sha256


def _require_no_sidecars(config_home: Path, created: _Created) -> None:
    _require_owned_dir(config_home, created)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(config_home / f"{DATABASE_FILE_NAME}{suffix}"):
            raise RestoreDrillError(StorageState.UNKNOWN, "恢复数据库遗留 sidecar", stage="verify")


__all__ = [
    "RESTORE_SCOPE",
    "RestoreDrillError",
    "RestoredProfile",
    "bundle_profile_id",
    "restore_candidate_bundle",
]
