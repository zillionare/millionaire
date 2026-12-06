"""Explicit v1 manifest for one cold SQLite snapshot.

This manifest is intentionally *not* a complete backup. It declares only:

- the fixed snapshot relative path ``config/quantide.db``;
- the verified database schema version (v1);
- the actual byte count and SHA-256 of that file;
- the creation time and controlled reason/scope metadata.

It records that configuration, market data and external user files are not
included and that :func:`verify_database_backup_manifest` proves only this
single-file snapshot. A complete-profile restore or ``migrate apply`` must not
treat it as a validated full backup.

The writer publishes after re-verifying the real snapshot on disk; it never
reads application configuration or accepts absolute paths, secrets or arbitrary
file trees. Verification is strictly read-only, re-hashes content, rejects
missing/tampered/symlinked files and never uses a manifest declaration in place
of an actual file check. Diagnostics do not echo manifest values or file
content.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import StorageState, open_read_only_database
from quantide.migrations.backup import DatabaseSnapshot
from quantide.migrations.baseline import BASELINE_VERSION
from quantide.migrations.errors import StorageGateError
from quantide.migrations.profile import inspect_connection_strict

BACKUP_MANIFEST_NAME = "backup_manifest.json"
BACKUP_MANIFEST_VERSION = 1
SNAPSHOT_RELATIVE_PATH = "config/quantide.db"

_SCOPE = "database_snapshot"
_REASONS = frozenset({"manual", "upgrade"})
_MAX_MANIFEST_BYTES = 64 * 1024
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_HASH_CHUNK = 1024 * 1024
MANIFEST_ENVELOPE_KEYS = frozenset(
    {
        "backup_version",
        "scope",
        "complete_backup",
        "reason",
        "created_at",
        "versions",
        "includes",
        "files",
    }
)
_TOP_KEYS = MANIFEST_ENVELOPE_KEYS
_INCLUDES = {
    "database": True,
    "config": False,
    "data": False,
    "user_files": False,
}
_FILE_KEYS = frozenset({"path", "bytes", "sha256"})


class ManifestError(StorageGateError):
    """A backup manifest was refused or failed at a named stage."""


@dataclass(frozen=True)
class DatabaseBackupManifest:
    """Strictly verified metadata for one single-database snapshot."""

    root: Path
    manifest_path: Path
    snapshot_path: Path
    created_at: str
    reason: str
    db_schema: int
    bytes: int
    sha256: str


def write_database_backup_manifest(
    snapshot: DatabaseSnapshot,
    backup_root: str | Path,
    *,
    reason: str = "manual",
    created_at: datetime.datetime | None = None,
) -> DatabaseBackupManifest:
    """Publish the v1 manifest for a snapshot already stored at the fixed path.

    The snapshot is re-inspected and re-hashed before the manifest is staged and
    atomically hard-linked. An existing or racing manifest is never overwritten.
    """
    root = _external_directory(backup_root)
    if reason not in _REASONS:
        raise ManifestError(StorageState.UNKNOWN, "备份用途不在允许范围", stage="manifest")
    snapshot_path = _fixed_snapshot_path(root, snapshot.path)
    manifest_path = root / BACKUP_MANIFEST_NAME
    if os.path.lexists(manifest_path):
        raise ManifestError(StorageState.UNKNOWN, "备份清单已存在，拒绝覆盖", stage="target")

    _require_regular_path(root, snapshot_path)
    size, digest, db_schema = _inspect_snapshot_file(snapshot_path, stage="snapshot")
    if size != snapshot.bytes or digest != snapshot.sha256 or db_schema != snapshot.db_schema:
        raise ManifestError(
            StorageState.UNKNOWN,
            "快照元数据与磁盘实际内容不一致，拒绝写清单",
            stage="snapshot",
        )

    stamp = _format_created_at(created_at)
    payload = {
        "backup_version": BACKUP_MANIFEST_VERSION,
        "scope": _SCOPE,
        "complete_backup": False,
        "reason": reason,
        "created_at": stamp,
        "versions": {"db_schema": db_schema},
        "includes": dict(_INCLUDES),
        "files": [{"path": SNAPSHOT_RELATIVE_PATH, "bytes": size, "sha256": digest}],
    }
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )
    _publish_manifest(root, encoded)
    return DatabaseBackupManifest(
        root=root,
        manifest_path=manifest_path.resolve(),
        snapshot_path=snapshot_path,
        created_at=stamp,
        reason=reason,
        db_schema=db_schema,
        bytes=size,
        sha256=digest,
    )


def verify_database_backup_manifest(
    backup_root: str | Path,
) -> DatabaseBackupManifest:
    """Read-only verification of a v1 single-database backup manifest.

    Nothing is created, rewritten or deleted. The snapshot is re-hashed and
    re-inspected; the manifest cannot substitute its own declarations for the
    real bytes on disk.
    """
    root = _external_directory(backup_root)
    manifest_path = root / BACKUP_MANIFEST_NAME
    payload = _read_manifest(manifest_path)
    stamp, reason, db_schema = _parse_manifest(payload)
    snapshot_path = _fixed_snapshot_path(root, root / SNAPSHOT_RELATIVE_PATH)
    _require_regular_path(root, snapshot_path)
    declared = _parse_snapshot_entry(payload["files"])

    try:
        size = snapshot_path.stat().st_size
    except OSError:
        raise ManifestError(StorageState.MISSING, "备份快照文件不存在", stage="missing") from None
    if size != declared["bytes"]:
        raise ManifestError(StorageState.UNKNOWN, "备份快照字节数与清单不一致", stage="size")
    digest = _hash_file(snapshot_path)
    if digest != declared["sha256"]:
        raise ManifestError(StorageState.UNKNOWN, "备份快照 SHA-256 与清单不一致", stage="digest")
    actual_size, actual_digest, actual_schema = _inspect_snapshot_file(
        snapshot_path, stage="content"
    )
    if actual_size != size or actual_digest != digest or actual_schema != db_schema:
        raise ManifestError(
            StorageState.UNKNOWN, "备份快照真实内容与清单声明不一致", stage="content"
        )
    return DatabaseBackupManifest(
        root=root,
        manifest_path=manifest_path.resolve(),
        snapshot_path=snapshot_path,
        created_at=stamp,
        reason=reason,
        db_schema=db_schema,
        bytes=size,
        sha256=digest,
    )


def _external_directory(value: str | Path) -> Path:
    try:
        root = external_runtime_path(value).resolve()
    except (OSError, ValueError):
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单目录必须位于源码树之外", stage="path"
        ) from None
    if not root.is_dir():
        raise ManifestError(StorageState.MISSING, "备份清单目录不存在", stage="path")
    return root


def _fixed_snapshot_path(root: Path, candidate: Path) -> Path:
    expected = root / SNAPSHOT_RELATIVE_PATH
    try:
        actual = Path(os.path.abspath(candidate))
    except OSError:
        raise ManifestError(StorageState.UNKNOWN, "快照路径无法解析", stage="snapshot") from None
    if actual != Path(os.path.abspath(expected)):
        raise ManifestError(
            StorageState.UNKNOWN,
            "快照必须位于固定的 config/quantide.db 相对位置",
            stage="snapshot",
        )
    return expected


def _read_manifest(path: Path) -> dict[str, object]:
    if not os.path.lexists(path):
        raise ManifestError(StorageState.MISSING, "备份清单不存在", stage="manifest")
    if path.is_symlink() or not path.is_file():
        raise ManifestError(StorageState.UNKNOWN, "备份清单必须是普通文件", stage="manifest")
    try:
        size = path.stat().st_size
    except OSError:
        raise ManifestError(StorageState.UNKNOWN, "无法读取备份清单", stage="manifest") from None
    if size == 0 or size > _MAX_MANIFEST_BYTES:
        raise ManifestError(StorageState.UNKNOWN, "备份清单大小不在允许范围", stage="manifest")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单不是有效 JSON", stage="manifest"
        ) from None
    if not isinstance(payload, dict):
        raise ManifestError(StorageState.UNKNOWN, "备份清单顶层必须是 JSON 对象", stage="manifest")
    return payload


def _parse_manifest(payload: dict[str, object]) -> tuple[str, str, int]:
    if set(payload) != _TOP_KEYS:
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单字段集合不符合 v1 契约", stage="manifest"
        )
    version = payload["backup_version"]
    if type(version) is not int or version != BACKUP_MANIFEST_VERSION:
        raise ManifestError(StorageState.UNKNOWN, "备份清单版本不受支持", stage="manifest")
    if payload["scope"] != _SCOPE or payload["complete_backup"] is not False:
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单必须是单库快照且非完整备份", stage="manifest"
        )
    reason = payload["reason"]
    if not isinstance(reason, str) or reason not in _REASONS:
        raise ManifestError(StorageState.UNKNOWN, "备份清单用途不在允许范围", stage="manifest")
    created_at = _parse_created_at(payload["created_at"])
    versions = payload["versions"]
    if not isinstance(versions, dict) or set(versions) != {"db_schema"}:
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单版本字段不符合单库范围", stage="manifest"
        )
    db_schema = versions["db_schema"]
    if type(db_schema) is not int or db_schema != BASELINE_VERSION:
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单数据库版本不在支持范围", stage="manifest"
        )
    includes = payload["includes"]
    if not isinstance(includes, dict) or includes != _INCLUDES:
        raise ManifestError(StorageState.UNKNOWN, "备份清单包含范围声明不合法", stage="manifest")
    _parse_snapshot_entry(payload["files"])
    return created_at, reason, db_schema


def _parse_snapshot_entry(files: object) -> dict[str, object]:
    if not isinstance(files, list) or len(files) != 1:
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单必须且只能列出一个快照文件", stage="manifest"
        )
    entry = files[0]
    if not isinstance(entry, dict) or set(entry) != _FILE_KEYS:
        raise ManifestError(
            StorageState.UNKNOWN, "备份清单文件项字段不符合 v1 契约", stage="manifest"
        )
    path = entry["path"]
    _validate_relative_path(path)
    if path != SNAPSHOT_RELATIVE_PATH:
        raise ManifestError(StorageState.UNKNOWN, "备份清单快照路径不是固定安全位置", stage="path")
    size = entry["bytes"]
    if type(size) is not int or size <= 0:
        raise ManifestError(StorageState.UNKNOWN, "备份清单字节数不合法", stage="manifest")
    digest = entry["sha256"]
    if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(digest):
        raise ManifestError(StorageState.UNKNOWN, "备份清单 SHA-256 不合法", stage="manifest")
    return entry


def _validate_relative_path(value: object) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ManifestError(StorageState.UNKNOWN, "备份清单路径必须是相对路径", stage="path")
    if "\\" in value or ":" in value or any(ord(char) < 32 for char in value):
        raise ManifestError(StorageState.UNKNOWN, "备份清单路径包含非法字符", stage="path")
    pure = PurePosixPath(value)
    if pure.is_absolute() or value != pure.as_posix():
        raise ManifestError(StorageState.UNKNOWN, "备份清单路径越界或未规范化", stage="path")
    if any(part in {"", ".", ".."} for part in pure.parts):
        raise ManifestError(StorageState.UNKNOWN, "备份清单路径包含越界段", stage="path")


def _parse_created_at(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ManifestError(StorageState.UNKNOWN, "备份清单时间不合法", stage="manifest")
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise ManifestError(StorageState.UNKNOWN, "备份清单时间不合法", stage="manifest") from None
    if parsed.tzinfo is None or parsed.utcoffset() != datetime.timedelta(0):
        raise ManifestError(StorageState.UNKNOWN, "备份清单时间必须是 UTC", stage="manifest")
    return value


def _format_created_at(value: datetime.datetime | None) -> str:
    stamp = value or datetime.datetime.now(datetime.UTC)
    if stamp.tzinfo is None:
        raise ManifestError(StorageState.UNKNOWN, "备份清单时间必须带时区", stage="manifest")
    return stamp.astimezone(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _require_regular_path(root: Path, path: Path) -> None:
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ManifestError(StorageState.UNKNOWN, "备份快照路径不能是符号链接", stage="path")
    if not path.exists() or not path.is_file():
        raise ManifestError(StorageState.MISSING, "备份快照文件不存在", stage="missing")
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            raise ManifestError(StorageState.UNKNOWN, "备份快照路径越界", stage="path")
    except OSError:
        raise ManifestError(StorageState.UNKNOWN, "备份快照路径无法解析", stage="path") from None


def _inspect_snapshot_file(path: Path, *, stage: str) -> tuple[int, str, int]:
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(path.with_name(path.name + suffix)):
            raise ManifestError(
                StorageState.UNKNOWN,
                "备份快照存在附属日志文件，拒绝声明为冷快照",
                stage="content" if stage == "content" else "snapshot",
            )
    try:
        connection = open_read_only_database(path)
    except sqlite3.Error:
        raise ManifestError(StorageState.UNKNOWN, "无法只读打开备份快照", stage=stage) from None
    try:
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.Error:
            raise ManifestError(
                StorageState.UNKNOWN, "无法读取备份快照完整性", stage=stage
            ) from None
        if not integrity or integrity[0] != "ok":
            raise ManifestError(StorageState.UNKNOWN, "备份快照完整性检查未通过", stage=stage)
        inspection = inspect_connection_strict(connection)
    finally:
        connection.close()
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise ManifestError(StorageState.UNKNOWN, "备份快照未通过 v1 版本与结构校验", stage=stage)
    if (
        inspection.user_version != BASELINE_VERSION
        or inspection.migration_version != BASELINE_VERSION
    ):
        raise ManifestError(StorageState.UNKNOWN, "备份快照数据库版本不在支持范围", stage=stage)
    try:
        size = path.stat().st_size
        digest = _hash_file(path)
    except OSError:
        raise ManifestError(StorageState.UNKNOWN, "无法读取备份快照内容", stage=stage) from None
    return size, digest, BASELINE_VERSION


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _publish_exclusive(destination: Path, data: bytes, *, kind: str) -> tuple[int, int]:
    """Stage bytes privately, fsync, then hard-link them to a new path.

    Returns the staged file's device and inode so callers can prove ownership
    later without re-statting a path another process may have replaced.
    """
    try:
        descriptor, name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
        )
    except OSError:
        raise ManifestError(
            StorageState.UNKNOWN, f"无法创建{kind}暂存文件", stage="publish"
        ) from None
    staging = Path(name)
    try:
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
                info = os.fstat(handle.fileno())
            if os.name != "nt":
                os.chmod(staging, 0o600)
        except OSError:
            raise ManifestError(
                StorageState.UNKNOWN, f"无法写入{kind}暂存文件", stage="publish"
            ) from None
        try:
            os.link(staging, destination)
        except FileExistsError:
            raise ManifestError(
                StorageState.UNKNOWN, f"{kind}已存在，拒绝覆盖", stage="target"
            ) from None
        except OSError:
            raise ManifestError(
                StorageState.UNKNOWN,
                f"平台不支持原子且不覆盖的{kind}发布",
                stage="publish",
            ) from None
        return info.st_dev, info.st_ino
    finally:
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass


def _publish_manifest(root: Path, encoded: str) -> None:
    _publish_exclusive(root / BACKUP_MANIFEST_NAME, encoded.encode("utf-8"), kind="备份清单")


__all__ = [
    "BACKUP_MANIFEST_NAME",
    "BACKUP_MANIFEST_VERSION",
    "MANIFEST_ENVELOPE_KEYS",
    "SNAPSHOT_RELATIVE_PATH",
    "DatabaseBackupManifest",
    "ManifestError",
    "verify_database_backup_manifest",
    "write_database_backup_manifest",
]
