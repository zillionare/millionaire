"""Read-only content verification for one candidate profile bundle.

These checks run after the manifest has been parsed: they prove the on-disk file
set, core profile pairing and every declared digest match the manifest. They are
kept separate from assembly/serialization so each module stays small; the
manifest parser owns the field contract, this module owns the bytes.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from quantide.data.schema_guard import StorageState, open_read_only_database
from quantide.migrations.backup_bundle import (
    BUNDLE_MANIFEST_NAME,
    CORE_DIRECTORY,
    USER_DIRECTORY,
    BundleError,
    BundleFile,
    _layout_for,
    _ParsedBundle,
)
from quantide.migrations.backup_manifest import _hash_file
from quantide.migrations.profile_backup import (
    DATABASE_RELATIVE_PATH,
    ProfileBackupError,
    verify_profile_backup,
)
from quantide.migrations.user_staging import (
    LIMITATION_SHARED_WORKSPACE,
    StagingError,
    _scandir_types,
)
from quantide.migrations.workspace_rules import (
    build_workspace_roles,
    workspace_semantics_problem,
)


def verify_bundle_contents(root: Path, parsed: _ParsedBundle) -> None:
    entries = (parsed.core_manifest,) + parsed.core_files + parsed.user_files
    dirs, files = _layout_for(root, entries)
    dirs.add((USER_DIRECTORY,))
    actual_dirs, actual_files = _scan_bundle_tree(root)
    expected_files = set(files) | {(BUNDLE_MANIFEST_NAME,)}
    if actual_dirs != dirs or actual_files != expected_files:
        raise BundleError(StorageState.UNKNOWN, "包内文件集合与清单声明不一致", stage="verify")
    _verify_core_part(root, parsed)
    for item in parsed.core_files + parsed.user_files:
        _verify_declared_file(root, item)
    _verify_core_manifest_file(root, parsed)
    _verify_workspace_semantics(root, parsed)


def _verify_workspace_semantics(root: Path, parsed: _ParsedBundle) -> None:
    """Cross-check layout facts against settings read from the verified snapshot.

    The database bytes were already proven against the manifest, so the
    immutable read here only reads the bundle's own snapshot, never the old
    host. The same pure rules restore later applies are evaluated now, so a
    manifest-only relabel is refused by ``verify_profile_bundle`` itself.
    """
    settings = _snapshot_settings(root / CORE_DIRECTORY / DATABASE_RELATIVE_PATH)
    problem = workspace_semantics_problem(
        build_workspace_roles(
            [(item.path, item.role) for item in parsed.user_files],
            {item.name: item.kind for item in parsed.workspaces},
        ),
        settings[0],
        settings[1],
        shared_limitation=LIMITATION_SHARED_WORKSPACE in parsed.limitations,
    )
    if problem is not None:
        raise BundleError(
            StorageState.UNKNOWN,
            "包级工作区布局事实与快照设置或角色矛盾",
            stage="manifest",
        )


def _snapshot_settings(path: Path) -> tuple[str, str]:
    try:
        with closing(open_read_only_database(path)) as connection:
            row = connection.execute(
                "SELECT factor_dir, strategy_dir FROM app_state WHERE id = 1"
            ).fetchone()
    except (sqlite3.Error, OSError, ValueError):
        raise BundleError(
            StorageState.UNKNOWN, "无法只读读取包内快照设置", stage="content"
        ) from None
    if row is None:
        return "", ""
    return str(row[0] or ""), str(row[1] or "")


def _verify_core_part(root: Path, parsed: _ParsedBundle) -> None:
    try:
        core = verify_profile_backup(root / CORE_DIRECTORY)
    except ProfileBackupError as error:
        raise BundleError(error.state, error.detail, stage=error.stage) from None
    versions = {
        "db_schema": core.db_schema,
        "config": core.config_version,
        "data_layout": core.data_layout_version,
    }
    if versions != parsed.versions:
        raise BundleError(StorageState.UNKNOWN, "核心版本与包级清单不一致", stage="content")
    declared = {(item.role, item.bytes, item.sha256) for item in parsed.core_files}
    actual = {(item.role, item.bytes, item.sha256) for item in core.files}
    if declared != actual:
        raise BundleError(StorageState.UNKNOWN, "核心文件声明与实际不一致", stage="content")


def _verify_core_manifest_file(root: Path, parsed: _ParsedBundle) -> None:
    path = root / parsed.core_manifest.path
    try:
        size = path.stat().st_size
        digest = _hash_file(path)
    except OSError:
        raise BundleError(StorageState.UNKNOWN, "无法读取核心备份清单", stage="content") from None
    if size != parsed.core_manifest.bytes or digest != parsed.core_manifest.sha256:
        raise BundleError(StorageState.UNKNOWN, "核心备份清单与包级声明不一致", stage="digest")


def _verify_declared_file(root: Path, item: BundleFile) -> None:
    path = root / item.path
    try:
        size = path.stat().st_size
        digest = _hash_file(path)
    except OSError:
        raise BundleError(StorageState.UNKNOWN, "无法读取包内文件", stage="content") from None
    if size != item.bytes:
        raise BundleError(StorageState.UNKNOWN, "包内文件字节数与清单不一致", stage="size")
    if digest != item.sha256:
        raise BundleError(StorageState.UNKNOWN, "包内文件 SHA-256 与清单不一致", stage="digest")


def _scan_bundle_tree(
    root: Path,
) -> tuple[set[tuple[str, ...]], set[tuple[str, ...]]]:
    dirs: set[tuple[str, ...]] = set()
    files: set[tuple[str, ...]] = set()
    pending: list[tuple[tuple[str, ...], Path]] = [((), root)]
    while pending:
        relative, directory = pending.pop()
        try:
            entries = _scandir_types(directory)
        except StagingError:
            raise BundleError(StorageState.UNKNOWN, "无法读取包内目录", stage="verify") from None
        for name, symlink, is_dir, is_file in entries:
            child = relative + (name,)
            if symlink:
                raise BundleError(StorageState.UNKNOWN, "包内出现链接", stage="verify")
            if is_dir:
                dirs.add(child)
                pending.append((child, directory / name))
            elif is_file:
                files.add(child)
            else:
                raise BundleError(StorageState.UNKNOWN, "包内出现非普通文件", stage="verify")
    return dirs, files


__all__ = ["verify_bundle_contents"]
