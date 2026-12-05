"""Offline config-manifest migration; no production successor is registered.

Only the version manifest is replaced. The SQLite business configuration is
backed up by the existing private profile writer, never exported into JSON.
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.core.atomic_files import atomic_path
from quantide.data.schema_guard import StorageState, database_file_guard
from quantide.migrations.activity import ProfileActivityError, exclusive_profile
from quantide.migrations.backup_bundle import BundleError, create_profile_bundle
from quantide.migrations.backup_eligibility import BackupEligibilityError, verify_migration_backup
from quantide.migrations.initialize import DATABASE_FILE_NAME
from quantide.migrations.manifests import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    PROFILE_ID_KEY,
    inspect_config_payload,
    inspect_data_payload,
)
from quantide.storage_versions import DB_SCHEMA_VERSION

_CONFIG_KEYS = frozenset(
    {"config_version", "app_version", "updated_at", "last_migration", PROFILE_ID_KEY, "stores"}
)
_SENSITIVE_MARKERS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
    "credential",
    "sessionkey",
    "authentication",
    "authorization",
)
_MAX_MANIFEST_BYTES = 1024 * 1024


class ConfigMigrationError(RuntimeError):
    """A refusal with static, input-free diagnostics."""

    def __init__(self, code: str, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "stage": self.stage, "message": self.detail}


@dataclass(frozen=True)
class ConfigMigrationStep:
    """One adjacent manifest-only step supplied by trusted internal code."""

    from_version: int
    to_version: int
    name: str
    checksum: str


@dataclass(frozen=True)
class ConfigMigrationResult:
    from_version: int
    to_version: int
    backup_root: Path
    step_name: str
    step_checksum: str
    warnings: tuple[str, ...]
    preserved_field_count: int


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    payload = dict(pairs)
    if len(payload) != len(pairs):
        raise ValueError("duplicate JSON field")
    return payload


def _reject_constant(_value: str) -> None:
    raise ValueError("invalid JSON constant")


def _manifest_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise OSError
    with path.open("rb") as stream:
        raw = stream.read(_MAX_MANIFEST_BYTES + 1)
    if not raw or len(raw) > _MAX_MANIFEST_BYTES:
        raise OSError
    return raw


def _parse_manifest(raw: bytes) -> dict[str, object]:
    payload = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
    )
    if not isinstance(payload, dict):
        raise ValueError("manifest is not an object")
    return payload


def _require_non_sensitive(payload: dict[str, object]) -> None:
    """Reject recognizable credential keys, even in objects inside arrays."""
    pending: list[object] = [payload]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            for key, value in item.items():
                normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
                if normalized == "auth" or any(mark in normalized for mark in _SENSITIVE_MARKERS):
                    raise ConfigMigrationError(
                        "CONFIG_SENSITIVE_FIELD_REFUSED",
                        "inspect",
                        "清单含疑似敏感字段，拒绝创建备份或写入。",
                    )
                pending.append(value)


def _select_step(
    source: int,
    target: int | None,
    registry: tuple[ConfigMigrationStep, ...],
) -> ConfigMigrationStep:
    if type(target) is not int or target != source + 1:
        raise ConfigMigrationError(
            "CONFIG_STEP_UNAVAILABLE",
            "plan",
            "目标不是可用的相邻配置版本。",
        )
    matches = [
        step for step in registry if (step.from_version, step.to_version) == (source, target)
    ]
    if len(matches) != 1:
        raise ConfigMigrationError(
            "CONFIG_STEP_UNAVAILABLE",
            "plan",
            "没有匹配的受信任配置迁移步骤。",
        )
    step = matches[0]
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", step.name) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}",
        step.checksum,
    ):
        raise ConfigMigrationError("CONFIG_STEP_INVALID", "plan", "配置迁移步骤元数据无效。")
    return step


@dataclass(frozen=True)
class _SourceSnapshot:
    config: bytes
    data: bytes
    database_stamp: tuple[int, int, int, int, int]


@dataclass(frozen=True)
class _Source:
    config: Path
    data: Path

    @property
    def config_manifest(self) -> Path:
        return self.config / CONFIG_MANIFEST_NAME

    @property
    def database(self) -> Path:
        return self.config / DATABASE_FILE_NAME

    def read(self) -> _SourceSnapshot:
        if self.database.is_symlink() or database_file_guard(self.database) is not None:
            raise OSError
        info = self.database.stat()
        return _SourceSnapshot(
            _manifest_bytes(self.config_manifest),
            _manifest_bytes(self.data / DATA_MANIFEST_NAME),
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
        )

    def require_unchanged(self, original: _SourceSnapshot) -> None:
        try:
            same = self.read() == original
        except OSError:
            same = False
        if not same:
            raise ConfigMigrationError(
                "CONFIG_CHANGED",
                "precheck",
                "来源 profile 已变化，拒绝写入。",
            )


def _inspect(source: _Source) -> tuple[_SourceSnapshot, dict[str, object], int]:
    try:
        original = source.read()
        config = _parse_manifest(original.config)
        data = _parse_manifest(original.data)
    except (OSError, ValueError, RecursionError):
        raise ConfigMigrationError(
            "CONFIG_UNREADABLE",
            "read",
            "无法读取有效的来源 profile。",
        ) from None
    inspection = inspect_config_payload(config)
    if inspection.state is StorageState.CONFIG_NEWER:
        raise ConfigMigrationError("CONFIG_NEWER", "inspect", "来源配置版本超前，拒绝迁移。")
    if inspection.state is not StorageState.CURRENT or inspection.version is None:
        raise ConfigMigrationError(
            "CONFIG_CRITICAL_FIELD_INVALID",
            "inspect",
            "配置清单关键字段无效。",
        )
    _require_non_sensitive(config)
    _require_non_sensitive(data)
    if inspect_data_payload(data).state is not StorageState.CURRENT:
        raise ConfigMigrationError("DATA_MANIFEST_INVALID", "inspect", "数据清单关键字段无效。")
    return original, config, inspection.version


def _create_backup(source: _Source, backup: Path) -> None:
    if backup.exists() or backup.is_symlink():
        raise ConfigMigrationError("BACKUP_TARGET_EXISTS", "backup", "备份目标已存在，拒绝覆盖。")
    try:
        create_profile_bundle(source.config, source.data, backup, reason="upgrade")
    except (BundleError, OSError, ValueError):
        raise ConfigMigrationError("BACKUP_FAILED", "backup", "迁移前备份创建失败。") from None


def _verify_backup(source: _Source, backup: Path, config_version: int) -> None:
    try:
        if source.database.is_symlink() or database_file_guard(source.database) is not None:
            raise OSError
        verified = verify_migration_backup(
            backup,
            config_home=source.config,
            data_home=source.data,
            db_path=source.database,
            expected_from=DB_SCHEMA_VERSION,
        )
        if verified.config_version != config_version:
            raise ValueError
    except (BackupEligibilityError, OSError, ValueError):
        raise ConfigMigrationError(
            "BACKUP_UNVERIFIED",
            "backup",
            "备份与当前源未通过核对。",
        ) from None


def _publish(path: Path, content: bytes) -> None:
    with atomic_path(path) as temporary:
        temporary.write_bytes(content)


def _restored(path: Path, content: bytes, original: bytes) -> bool:
    """Handle an atomic_path error after replace (e.g. directory fsync)."""
    try:
        if _manifest_bytes(path) == content:
            _publish(path, original)
    except OSError:
        pass
    try:
        return _manifest_bytes(path) == original
    except OSError:
        return False


def _write_manifest(path: Path, content: bytes, original: bytes) -> None:
    try:
        _publish(path, content)
    except OSError:
        if _restored(path, content, original):
            raise ConfigMigrationError(
                "CONFIG_WRITE_FAILED",
                "write",
                "写入失败，原清单字节已保全。",
            ) from None
        raise ConfigMigrationError(
            "CONFIG_WRITE_UNCERTAIN",
            "write",
            "写入状态无法确认，请核对迁前备份。",
        ) from None


def _successor_payload(config: dict[str, object], step: ConfigMigrationStep) -> bytes:
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    revised = dict(config)
    revised.update(
        config_version=step.to_version,
        updated_at=now,
        last_migration={
            "name": step.name,
            "checksum": step.checksum,
            "applied_at": now,
            "from_version": step.from_version,
            "to_version": step.to_version,
        },
    )
    try:
        content = (json.dumps(revised, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
        if len(content) > _MAX_MANIFEST_BYTES:
            raise ValueError
        return content
    except (ValueError, RecursionError):
        raise ConfigMigrationError("CONFIG_UNREADABLE", "plan", "后继清单无法安全编码。") from None


def migrate_config_manifest(
    config_home: str | Path,
    data_home: str | Path,
    backup_dir: str | Path,
    *,
    target_version: int | None = None,
    registry: tuple[ConfigMigrationStep, ...] = (),
) -> ConfigMigrationResult:
    """Apply one explicitly registered step under the offline profile locks.

    The registry is supplied by trusted code, not read from profile files or
    exposed on the CLI. An empty registry (the default) authorizes no writes.
    """
    try:
        source = _Source(external_runtime_path(config_home), external_runtime_path(data_home))
        backup = external_runtime_path(backup_dir)
    except (OSError, ValueError, RuntimeError):
        raise ConfigMigrationError("CONFIG_PATH_INVALID", "plan", "迁移路径无效。") from None
    original, config, version = _inspect(source)
    step = _select_step(version, target_version, registry)
    content = _successor_payload(config, step)
    try:
        with exclusive_profile(source.config, source.data):
            source.require_unchanged(original)
            _create_backup(source, backup)
            _verify_backup(source, backup, version)
            source.require_unchanged(original)
            _write_manifest(source.config_manifest, content, original.config)
    except ProfileActivityError:
        raise ConfigMigrationError(
            "PROFILE_NOT_STOPPED",
            "activity",
            "无法确认 profile 已停止。",
        ) from None

    count = len(config.keys() - _CONFIG_KEYS)
    warnings = ("CONFIG_UNKNOWN_FIELDS_PRESERVED",) if count else ()
    return ConfigMigrationResult(
        version,
        step.to_version,
        backup,
        step.name,
        step.checksum,
        warnings,
        count,
    )
