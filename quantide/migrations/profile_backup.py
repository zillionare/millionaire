"""Controlled backup of one stopped, paired v1 profile's three known files.

This package adds one narrowly scoped backup directory for an explicitly
stopped, paired v1 profile. It copies exactly three known files:

- ``config/quantide.db`` (cold SQLite snapshot via ``Connection.backup``);
- ``config/config_manifest.json`` (original bytes preserved);
- ``data_manifest.json`` (original bytes preserved).

Configuration JSON, market data, factors, strategies, extensions, models and
other external user files are **not** included. ``complete_backup`` and
``restore_ready`` are always false, so a full-profile restore or ``migrate
apply`` must not accept this directory as a validated full backup.

The target directory must be external, must not exist yet, and must not be
nested inside either source root. It is reserved with one exclusive
``os.mkdir``; files are published with private staging files and atomic
non-overwriting hard links. The manifest is published last as the completion
marker. A failure removes only files this call can prove it created and never
deletes unknown files. Verification is read-only, re-hashes the real bytes,
re-opens the SQLite snapshot, and re-checks the original manifest pairing.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import StorageInspection, StorageState
from quantide.migrations.backup import (
    _snapshot_stopped_database_with_identity,
    _SnapshotIdentity,
)
from quantide.migrations.backup_manifest import (
    _REASONS,
    BACKUP_MANIFEST_NAME,
    MANIFEST_ENVELOPE_KEYS,
    ManifestError,
    _format_created_at,
    _hash_file,
    _inspect_snapshot_file,
    _parse_created_at,
    _publish_exclusive,
    _read_manifest,
    _require_regular_path,
    _validate_relative_path,
)
from quantide.migrations.baseline import BASELINE_VERSION
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
)
from quantide.migrations.profile import inspect_production_profile
from quantide.storage_versions import CONFIG_VERSION, DATA_LAYOUT_VERSION

PROFILE_BACKUP_VERSION = 1
PROFILE_BACKUP_SCOPE = "profile_core"
CONFIG_DIRECTORY_NAME = "config"

DATABASE_RELATIVE_PATH = "config/quantide.db"
CONFIG_MANIFEST_RELATIVE_PATH = "config/config_manifest.json"
DATA_MANIFEST_RELATIVE_PATH = "data_manifest.json"
PROFILE_BACKUP_FILES = (
    DATABASE_RELATIVE_PATH,
    CONFIG_MANIFEST_RELATIVE_PATH,
    DATA_MANIFEST_RELATIVE_PATH,
)
_FILE_ROLES = {
    DATABASE_RELATIVE_PATH: "database",
    CONFIG_MANIFEST_RELATIVE_PATH: "config_manifest",
    DATA_MANIFEST_RELATIVE_PATH: "data_manifest",
}

_TOP_KEYS = MANIFEST_ENVELOPE_KEYS | {"restore_ready"}
_VERSION_KEYS = frozenset({"db_schema", "config", "data_layout"})
_FILE_KEYS = frozenset({"path", "role", "bytes", "sha256"})
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_MAX_SOURCE_MANIFEST_BYTES = 1024 * 1024
_HEX = frozenset("0123456789abcdef")

_INCLUDES = {
    "database": True,
    "config_manifest": True,
    "data_manifest": True,
    "config_files": False,
    "market_data": False,
    "user_files": False,
}


class ProfileBackupError(StorageGateError):
    """A profile backup was refused or failed at a named stage."""


@dataclass(frozen=True)
class ProfileBackupFile:
    """One verified file in the backup directory."""

    path: str
    role: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class ProfileBackupManifest:
    """Strictly verified metadata for the three-file profile backup."""

    root: Path
    manifest_path: Path
    created_at: str
    reason: str
    db_schema: int
    config_version: int
    data_layout_version: int
    files: tuple[ProfileBackupFile, ...]


@dataclass(frozen=True)
class _Source:
    config_root: Path
    data_root: Path
    database: Path
    config_manifest: Path
    data_manifest: Path
    config_bytes: bytes
    data_bytes: bytes
    database_fingerprint: tuple[int, int, int, int]


@dataclass(frozen=True)
class _Created:
    path: Path
    device: int
    inode: int
    sha256: str | None = None


@dataclass
class _Cleanup:
    files: list[_Created] = field(default_factory=list)
    directories: list[_Created] = field(default_factory=list)


@dataclass(frozen=True)
class _Published:
    bytes: int
    sha256: str


def create_profile_backup(
    config_home: str | Path,
    data_home: str | Path,
    destination: str | Path,
    *,
    reason: str = "manual",
    created_at: datetime.datetime | None = None,
) -> ProfileBackupManifest:
    """Create a new external backup directory for one stopped paired v1 profile."""
    manifest, _receipt = _create_profile_backup_with_ownership(
        config_home, data_home, destination, reason=reason, created_at=created_at
    )
    return manifest


def _create_profile_backup_with_ownership(
    config_home: str | Path,
    data_home: str | Path,
    destination: str | Path,
    *,
    reason: str = "manual",
    created_at: datetime.datetime | None = None,
) -> tuple[ProfileBackupManifest, _Cleanup]:
    """Create the backup and return the private creation-owned receipt.

    The receipt is the live ``_Cleanup`` ledger accumulated while this call was
    creating and publishing each artifact, so every recorded ``(device, inode)``
    comes from that creation/publish step rather than a later directory walk:

    - the target and ``config`` directories are recorded immediately after the
      exclusive ``os.mkdir`` that created them;
    - the database is recorded from the ``snapshot_stopped_database`` publish;
    - the three published files keep the ``(st_dev, st_ino)`` returned by
      ``_publish_exclusive`` for the staging descriptor it hard-linked.

    On success the caller owns those artifacts and gets the ledger back so it can
    prove/clean only them later; on failure this function removes only the
    artifacts it can prove it created and re-raises. ``create_profile_backup``
    is the public wrapper that discards the receipt and keeps the historical
    return contract.
    """
    source = _prepare_source(config_home, data_home, reason)
    cleanup = _Cleanup()
    try:
        target = _claim_target(destination, source, cleanup)
        payload = _write_bundle(target, source, cleanup, reason=reason, created_at=created_at)
        return _manifest_result(target, payload), cleanup
    except ManifestError as error:
        _cleanup_target(cleanup)
        raise ProfileBackupError(
            error.state, error.detail, stage=error.stage, inspection=error.inspection
        ) from None
    except BaseException:
        _cleanup_target(cleanup)
        raise


def verify_profile_backup(backup_root: str | Path) -> ProfileBackupManifest:
    """Read-only verification of the three-file profile backup directory."""
    root = _source_directory(backup_root, "备份目录")
    try:
        payload = _read_manifest(root / BACKUP_MANIFEST_NAME)
        created_at, reason, versions, declared = _parse_manifest(payload)
        _verify_declared_files(root, declared, versions)
        _require_backup_profile(root, versions)
    except ManifestError as error:
        raise ProfileBackupError(
            error.state, error.detail, stage=error.stage, inspection=error.inspection
        ) from None
    return ProfileBackupManifest(
        root=root,
        manifest_path=(root / BACKUP_MANIFEST_NAME).resolve(),
        created_at=created_at,
        reason=reason,
        db_schema=versions["db_schema"],
        config_version=versions["config"],
        data_layout_version=versions["data_layout"],
        files=declared,
    )


def _prepare_source(config_home: str | Path, data_home: str | Path, reason: str) -> _Source:
    if reason not in _REASONS:
        raise ProfileBackupError(StorageState.UNKNOWN, "备份用途不在允许范围", stage="manifest")
    config_root = _source_directory(config_home, "配置根")
    data_root = _source_directory(data_home, "数据根")
    source = _read_source(config_root, data_root)
    _require_current_source(source)
    return source


def _source_directory(value: str | Path, label: str) -> Path:
    raw = Path(value).expanduser().absolute()
    if raw.is_symlink():
        raise ProfileBackupError(StorageState.UNKNOWN, f"{label}不能是符号链接", stage="path")
    try:
        root = external_runtime_path(value).resolve()
    except (OSError, ValueError):
        raise ProfileBackupError(
            StorageState.UNKNOWN, f"{label}必须位于源码树之外", stage="path"
        ) from None
    if not root.is_dir():
        raise ProfileBackupError(StorageState.MISSING, f"{label}不存在或不是目录", stage="path")
    return root


def _read_source(config_root: Path, data_root: Path) -> _Source:
    database = config_root / DATABASE_FILE_NAME
    config_manifest = config_root / CONFIG_MANIFEST_NAME
    data_manifest = data_root / DATA_MANIFEST_NAME
    _require_source_file(database, "来源数据库")
    _require_source_file(config_manifest, "来源配置清单")
    _require_source_file(data_manifest, "来源数据清单")
    _require_no_sidecars(database, "来源数据库存在 WAL、共享内存或回滚日志 sidecar，拒绝冷备份")
    try:
        fingerprint = _database_fingerprint(database)
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "无法读取来源数据库状态", stage="source"
        ) from None
    return _Source(
        config_root=config_root,
        data_root=data_root,
        database=database,
        config_manifest=config_manifest,
        data_manifest=data_manifest,
        config_bytes=_read_manifest_bytes(config_manifest),
        data_bytes=_read_manifest_bytes(data_manifest),
        database_fingerprint=fingerprint,
    )


def _database_fingerprint(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _require_source_file(path: Path, label: str) -> None:
    if not os.path.lexists(path):
        raise ProfileBackupError(StorageState.MISSING, f"{label}不存在", stage="source")
    if path.is_symlink() or not path.is_file():
        raise ProfileBackupError(StorageState.UNKNOWN, f"{label}必须是普通文件", stage="source")


def _read_manifest_bytes(path: Path) -> bytes:
    try:
        size = path.stat().st_size
        if size == 0 or size > _MAX_SOURCE_MANIFEST_BYTES:
            raise OSError
        return path.read_bytes()
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "来源清单大小或读取异常", stage="source"
        ) from None


def _require_current_source(source: _Source) -> None:
    inspection = inspect_production_profile(
        source.database,
        config_manifest_path=source.config_manifest,
        data_manifest_path=source.data_manifest,
        config_dir=source.config_root,
        data_home=source.data_root,
    )
    _require_current_inspection(inspection, stage="source")


def _require_current_inspection(inspection: StorageInspection, *, stage: str) -> dict[str, int]:
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise ProfileBackupError(
            inspection.state,
            "profile 未通过生产 v1 版本、结构与配对校验",
            stage=stage,
            inspection=inspection,
        )
    db_schema = inspection.database.migration_version
    config_version = inspection.config.version
    data_version = inspection.data.version
    if db_schema is None or config_version is None or data_version is None:
        raise ProfileBackupError(StorageState.UNKNOWN, "profile 缺少可核验的存储版本", stage=stage)
    actual = {
        "db_schema": db_schema,
        "config": config_version,
        "data_layout": data_version,
    }
    expected = {
        "db_schema": BASELINE_VERSION,
        "config": CONFIG_VERSION,
        "data_layout": DATA_LAYOUT_VERSION,
    }
    if actual != expected:
        raise ProfileBackupError(StorageState.UNKNOWN, "profile 版本与预期不一致", stage=stage)
    return actual


def _claim_target(value: str | Path, source: _Source, cleanup: _Cleanup) -> Path:
    raw = Path(value).expanduser().absolute()
    if os.path.lexists(raw):
        raise ProfileBackupError(StorageState.UNKNOWN, "备份目标已存在，拒绝覆盖", stage="target")
    try:
        target = external_runtime_path(value).resolve()
    except (OSError, ValueError):
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份目标必须位于源码树之外", stage="path"
        ) from None
    if not target.parent.is_dir():
        raise ProfileBackupError(StorageState.MISSING, "备份目标父目录不存在", stage="path")
    for root in (source.config_root, source.data_root):
        if target == root or target.is_relative_to(root) or root.is_relative_to(target):
            raise ProfileBackupError(
                StorageState.UNKNOWN,
                "备份目标不能与来源根相同、包含或被包含",
                stage="target",
            )
    try:
        os.mkdir(target, 0o700)
    except FileExistsError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份目标已存在，拒绝覆盖", stage="target"
        ) from None
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "无法创建备份目标目录", stage="path"
        ) from None
    cleanup.directories.append(_record(target))
    _restrict_directory(target)
    return target


def _write_bundle(
    target: Path,
    source: _Source,
    cleanup: _Cleanup,
    *,
    reason: str,
    created_at: datetime.datetime | None,
) -> dict[str, object]:
    config_directory = target / CONFIG_DIRECTORY_NAME
    cleanup.directories.append(_make_directory(config_directory))
    _restrict_directory(config_directory)
    snapshot, snapshot_identity = _snapshot_stopped_database_with_identity(
        source.database, target / DATABASE_RELATIVE_PATH
    )
    _require_owned_database(target / DATABASE_RELATIVE_PATH, snapshot_identity)
    cleanup.files.append(
        _Created(
            target / DATABASE_RELATIVE_PATH,
            snapshot_identity.device,
            snapshot_identity.inode,
            snapshot.sha256,
        )
    )
    config_entry = _publish_bytes(
        target / CONFIG_MANIFEST_RELATIVE_PATH, source.config_bytes, cleanup
    )
    data_entry = _publish_bytes(target / DATA_MANIFEST_RELATIVE_PATH, source.data_bytes, cleanup)
    _require_source_unchanged(source)
    versions = _inspect_backup_profile(target, stage="verify")
    if snapshot.db_schema != versions["db_schema"]:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "数据库快照版本与备份 profile 不一致", stage="verify"
        )
    _require_published_bytes(
        target,
        _Published(snapshot.bytes, snapshot.sha256),
        config_entry,
        data_entry,
        snapshot_identity,
    )
    payload = _manifest_payload(
        _Published(snapshot.bytes, snapshot.sha256),
        config_entry,
        data_entry,
        versions,
        reason=reason,
        created_at=created_at,
    )
    _publish_manifest_bytes(target, payload, cleanup)
    return payload


def _record(path: Path, *, sha256: str | None = None) -> _Created:
    try:
        info = path.stat()
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "无法记录备份文件状态", stage="publish"
        ) from None
    return _Created(path, info.st_dev, info.st_ino, sha256)


def _require_owned_database(path: Path, identity: _SnapshotIdentity) -> None:
    """Refuse to proceed unless the target path is still this call's publish.

    ``identity`` is the staging file's ``(device, inode)`` captured at the
    snapshot's exclusive hard-link publish. If the target was replaced by a
    foreign file (same bytes or not) the inode differs and this refuses before
    the file is read into the manifest, verified, or later cleaned up.
    """
    try:
        info = os.lstat(path)
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份数据库文件不存在或不可访问", stage="publish"
        ) from None
    if not stat.S_ISREG(info.st_mode) or (
        info.st_dev,
        info.st_ino,
    ) != (identity.device, identity.inode):
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份数据库文件已被替换，拒绝继续", stage="target"
        )


def _make_directory(path: Path) -> _Created:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份目标内目录已存在", stage="target"
        ) from None
    except OSError:
        raise ProfileBackupError(StorageState.UNKNOWN, "无法创建备份目录", stage="path") from None
    return _record(path)


def _restrict_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "无法限制备份目录权限", stage="path"
        ) from None


def _publish_bytes(
    destination: Path, data: bytes, cleanup: _Cleanup, *, kind: str = "备份文件"
) -> _Published:
    try:
        device, inode = _publish_exclusive(destination, data, kind=kind)
    except ManifestError as error:
        raise ProfileBackupError(error.state, error.detail, stage=error.stage) from None
    digest = hashlib.sha256(data).hexdigest()
    cleanup.files.append(_Created(destination, device, inode, digest))
    return _Published(len(data), digest)


def _publish_manifest_bytes(target: Path, payload: dict[str, object], cleanup: _Cleanup) -> None:
    _publish_bytes(target / BACKUP_MANIFEST_NAME, _encode(payload), cleanup, kind="备份清单")


def _require_source_unchanged(source: _Source) -> None:
    for path, expected in (
        (source.config_manifest, source.config_bytes),
        (source.data_manifest, source.data_bytes),
    ):
        try:
            current = path.read_bytes()
        except OSError:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "来源清单在备份期间不可读", stage="source"
            ) from None
        if current != expected:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "来源清单在备份期间发生变化", stage="source"
            )
    try:
        fingerprint = _database_fingerprint(source.database)
    except OSError:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "来源数据库在备份期间不可读", stage="source"
        ) from None
    if fingerprint != source.database_fingerprint:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "来源数据库在备份期间发生变化", stage="source"
        )
    _require_no_sidecars(source.database, "来源数据库在备份期间出现 sidecar")


def _require_no_sidecars(database: Path, detail: str) -> None:
    for suffix in _SIDECAR_SUFFIXES:
        candidate = database.with_name(database.name + suffix)
        if os.path.lexists(candidate):
            raise ProfileBackupError(StorageState.UNKNOWN, detail, stage="source")


def _require_published_bytes(
    target: Path,
    database: _Published,
    config_entry: _Published,
    data_entry: _Published,
    database_identity: _SnapshotIdentity,
) -> None:
    # Confirm the database path is still the file this call published before
    # reading it; a replacement inode must never be hashed into the manifest.
    _require_owned_database(target / DATABASE_RELATIVE_PATH, database_identity)
    expected = (
        (DATABASE_RELATIVE_PATH, database),
        (CONFIG_MANIFEST_RELATIVE_PATH, config_entry),
        (DATA_MANIFEST_RELATIVE_PATH, data_entry),
    )
    for relative, entry in expected:
        path = target / relative
        _require_regular_path(target, path)
        try:
            size = path.stat().st_size
            digest = _hash_file(path)
        except OSError:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "无法读取备份文件", stage="verify"
            ) from None
        if size != entry.bytes:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份文件字节数与预期不一致", stage="size"
            )
        if digest != entry.sha256:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份文件 SHA-256 与预期不一致", stage="digest"
            )


def _inspect_backup_profile(root: Path, *, stage: str) -> dict[str, int]:
    inspection = inspect_production_profile(
        root / DATABASE_RELATIVE_PATH,
        config_manifest_path=root / CONFIG_MANIFEST_RELATIVE_PATH,
        data_manifest_path=root / DATA_MANIFEST_RELATIVE_PATH,
        config_dir=root / CONFIG_DIRECTORY_NAME,
        data_home=root,
    )
    return _require_current_inspection(inspection, stage=stage)


def _require_backup_profile(root: Path, versions: dict[str, int]) -> None:
    actual = _inspect_backup_profile(root, stage="content")
    if actual != versions:
        raise ProfileBackupError(
            StorageState.UNKNOWN,
            "备份 profile 版本与清单声明不一致",
            stage="content",
        )


def _manifest_payload(
    database: _Published,
    config_manifest: _Published,
    data_manifest: _Published,
    versions: dict[str, int],
    *,
    reason: str,
    created_at: datetime.datetime | None,
) -> dict[str, object]:
    return {
        "backup_version": PROFILE_BACKUP_VERSION,
        "scope": PROFILE_BACKUP_SCOPE,
        "complete_backup": False,
        "restore_ready": False,
        "reason": reason,
        "created_at": _format_created_at(created_at),
        "versions": {
            "db_schema": versions["db_schema"],
            "config": versions["config"],
            "data_layout": versions["data_layout"],
        },
        "includes": dict(_INCLUDES),
        "files": [
            {
                "path": relative,
                "role": _FILE_ROLES[relative],
                "bytes": entry.bytes,
                "sha256": entry.sha256,
            }
            for relative, entry in zip(
                PROFILE_BACKUP_FILES,
                (database, config_manifest, data_manifest),
                strict=True,
            )
        ],
    }


def _encode(payload: dict[str, object]) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")


def _manifest_result(target: Path, payload: dict[str, object]) -> ProfileBackupManifest:
    versions = payload["versions"]
    assert isinstance(versions, dict)
    return ProfileBackupManifest(
        root=target,
        manifest_path=(target / BACKUP_MANIFEST_NAME).resolve(),
        created_at=str(payload["created_at"]),
        reason=str(payload["reason"]),
        db_schema=int(versions["db_schema"]),
        config_version=int(versions["config"]),
        data_layout_version=int(versions["data_layout"]),
        files=_parse_files(payload["files"]),
    )


def _verify_declared_files(
    root: Path,
    declared: tuple[ProfileBackupFile, ...],
    versions: dict[str, int],
) -> None:
    database = root / DATABASE_RELATIVE_PATH
    _require_regular_path(root, database)
    size, digest, schema = _inspect_snapshot_file(database, stage="content")
    if schema != versions["db_schema"]:
        raise ProfileBackupError(
            StorageState.UNKNOWN,
            "备份清单数据库版本与实际内容不一致",
            stage="content",
        )
    _require_declared(declared[0], DATABASE_RELATIVE_PATH)
    _require_measure(declared[0], size, digest)
    for entry, relative in zip(
        declared[1:],
        (CONFIG_MANIFEST_RELATIVE_PATH, DATA_MANIFEST_RELATIVE_PATH),
        strict=True,
    ):
        path = root / relative
        _require_regular_path(root, path)
        try:
            actual_size = path.stat().st_size
            actual_digest = _hash_file(path)
        except OSError:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "无法读取备份文件", stage="content"
            ) from None
        _require_declared(entry, relative)
        _require_measure(entry, actual_size, actual_digest)


def _parse_manifest(
    payload: dict[str, object],
) -> tuple[str, str, dict[str, int], tuple[ProfileBackupFile, ...]]:
    if set(payload) != _TOP_KEYS:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单字段集合不符合 v1 契约", stage="manifest"
        )
    version = payload["backup_version"]
    if type(version) is not int or version != PROFILE_BACKUP_VERSION:
        raise ProfileBackupError(StorageState.UNKNOWN, "备份清单版本不受支持", stage="manifest")
    if payload["scope"] != PROFILE_BACKUP_SCOPE:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单范围不是 profile_core", stage="manifest"
        )
    if payload["complete_backup"] is not False:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单不得声明为完整备份", stage="manifest"
        )
    if payload["restore_ready"] is not False:
        raise ProfileBackupError(StorageState.UNKNOWN, "备份清单不得声明可恢复", stage="manifest")
    reason = payload["reason"]
    if not isinstance(reason, str) or reason not in _REASONS:
        raise ProfileBackupError(StorageState.UNKNOWN, "备份清单用途不在允许范围", stage="manifest")
    created_at = _parse_created_at(payload["created_at"])
    versions = _parse_versions(payload["versions"])
    _parse_includes(payload["includes"])
    files = _parse_files(payload["files"])
    return created_at, reason, versions, files


def _parse_versions(value: object) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != _VERSION_KEYS:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单版本字段不符合契约", stage="manifest"
        )
    expected = {
        "db_schema": BASELINE_VERSION,
        "config": CONFIG_VERSION,
        "data_layout": DATA_LAYOUT_VERSION,
    }
    for key, wanted in expected.items():
        actual = value[key]
        if type(actual) is not int or actual != wanted:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份清单版本不在支持范围", stage="manifest"
            )
    return dict(expected)


def _parse_includes(value: object) -> None:
    if not isinstance(value, dict) or set(value) != set(_INCLUDES):
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单包含范围字段不符合契约", stage="manifest"
        )
    for key, wanted in _INCLUDES.items():
        actual = value[key]
        if type(actual) is not bool or actual is not wanted:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份清单包含范围声明不合法", stage="manifest"
            )


def _parse_files(value: object) -> tuple[ProfileBackupFile, ...]:
    if not isinstance(value, list) or len(value) != len(PROFILE_BACKUP_FILES):
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单必须列出三个固定文件", stage="manifest"
        )
    files: list[ProfileBackupFile] = []
    for entry, relative in zip(value, PROFILE_BACKUP_FILES, strict=True):
        if not isinstance(entry, dict) or set(entry) != _FILE_KEYS:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份清单文件项字段不符合契约", stage="manifest"
            )
        _validate_relative_path(entry["path"])
        if entry["path"] != relative:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份清单文件路径不是固定安全位置", stage="path"
            )
        if entry["role"] != _FILE_ROLES[relative]:
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份清单文件角色不匹配", stage="manifest"
            )
        size = entry["bytes"]
        if type(size) is not int or size <= 0:
            raise ProfileBackupError(StorageState.UNKNOWN, "备份清单字节数不合法", stage="manifest")
        digest = entry["sha256"]
        if not _is_sha256(digest):
            raise ProfileBackupError(
                StorageState.UNKNOWN, "备份清单 SHA-256 不合法", stage="manifest"
            )
        files.append(
            ProfileBackupFile(
                path=relative,
                role=_FILE_ROLES[relative],
                bytes=size,
                sha256=digest,
            )
        )
    return tuple(files)


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in _HEX for char in value)


def _require_declared(entry: ProfileBackupFile, path: str) -> None:
    if entry.path != path or entry.role != _FILE_ROLES[path]:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份清单文件项与固定路径不一致", stage="manifest"
        )


def _require_measure(entry: ProfileBackupFile, size: int, digest: str) -> None:
    if entry.bytes != size:
        raise ProfileBackupError(StorageState.UNKNOWN, "备份文件字节数与清单不一致", stage="size")
    if entry.sha256 != digest:
        raise ProfileBackupError(
            StorageState.UNKNOWN, "备份文件 SHA-256 与清单不一致", stage="digest"
        )


def _cleanup_target(cleanup: _Cleanup) -> None:
    for item in reversed(cleanup.files):
        _remove_owned_file(item)
    for item in reversed(cleanup.directories):
        _remove_owned_directory(item)


def _remove_owned_file(item: _Created) -> None:
    try:
        if item.path.is_symlink():
            return
        info = item.path.stat()
        if (info.st_dev, info.st_ino) != (item.device, item.inode):
            return
        if item.sha256 is not None and _hash_file(item.path) != item.sha256:
            return
        item.path.unlink()
    except OSError:
        pass


def _remove_owned_directory(item: _Created) -> None:
    try:
        if item.path.is_symlink():
            return
        info = item.path.stat()
        if (info.st_dev, info.st_ino) == (item.device, item.inode):
            os.rmdir(item.path)
    except OSError:
        pass


__all__ = [
    "CONFIG_MANIFEST_RELATIVE_PATH",
    "DATABASE_RELATIVE_PATH",
    "DATA_MANIFEST_RELATIVE_PATH",
    "PROFILE_BACKUP_FILES",
    "PROFILE_BACKUP_SCOPE",
    "PROFILE_BACKUP_VERSION",
    "ProfileBackupError",
    "ProfileBackupFile",
    "ProfileBackupManifest",
    "create_profile_backup",
    "verify_profile_backup",
]
