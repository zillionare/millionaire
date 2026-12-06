"""Explicit v1 config/data manifests for a brand-new external profile.

The writers in this module only create a manifest at a path that does not exist
yet. Existing v1 manifests are read-only no-ops; damaged, newer or inconsistent
manifests are refused without modification. A fresh manifest is staged in its
own directory and published with a non-overwriting hard link, so a concurrent
writer can never lose its file to this process.

Manifests contain only relative storage paths, version facts, timestamps and a
random ``profile_id`` that pairs one config manifest with one data manifest.
They never read application settings and never record absolute paths, tokens,
account details or other user configuration.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from quantide.config.branding import get_runtime_version
from quantide.config.output_paths import external_runtime_path
from quantide.data.schema_guard import (
    ManifestInspection,
    StorageState,
    inspect_database,
    inspect_manifest_payload,
    read_manifest_document,
)
from quantide.migrations.baseline import (
    BASELINE_CHECKSUM,
    BASELINE_NAME,
    BASELINE_VERSION,
    PRODUCTION_REGISTRY,
)
from quantide.storage_versions import (
    CONFIG_VERSION,
    DATA_LAYOUT_VERSION,
    MODEL_FORMAT_VERSION,
    PLUGIN_API_VERSION,
)

CONFIG_MANIFEST_NAME = "config_manifest.json"
DATA_MANIFEST_NAME = "data_manifest.json"

#: Random, non-sensitive identifier that pairs the config and data manifests of
#: one profile. It is independent of paths, app version and timestamps so a
#: matched file set can be moved to a new location and still be inspected.
PROFILE_ID_KEY = "profile_id"
PROFILE_ID_PREFIX = "profile-"
_PROFILE_ID_PATTERN = re.compile(r"^profile-[0-9a-f]{32}$")


def new_profile_id() -> str:
    """Return a fresh random pairing identifier without sensitive content."""
    return PROFILE_ID_PREFIX + uuid.uuid4().hex


def is_valid_profile_id(value: object) -> bool:
    """Whether ``value`` has the v1 profile pairing identifier format."""
    return isinstance(value, str) and bool(_PROFILE_ID_PATTERN.fullmatch(value))


@dataclass(frozen=True)
class ManifestStore:
    """One known piece of durable storage declared by a v1 manifest."""

    kind: str
    path: str
    schema_version: int
    rebuildable: bool

    def as_dict(self) -> dict[str, object]:
        """Return the public JSON shape for a store declaration."""
        return {
            "kind": self.kind,
            "path": self.path,
            "schema_version": self.schema_version,
            "rebuildable": self.rebuildable,
        }


#: Config-home storage. User strategies, extensions, model metadata, saved
#: reports and the SQLite database are facts and must survive upgrades; the
#: installed copy of the bundled sample set can be rebuilt from packaged assets.
#: Paths are relative to the config directory.
CONFIG_STORES: tuple[ManifestStore, ...] = (
    ManifestStore("database", "quantide.db", BASELINE_VERSION, False),
    ManifestStore("user_factors", "factors", PLUGIN_API_VERSION, False),
    ManifestStore("user_strategies", "strategies", PLUGIN_API_VERSION, False),
    ManifestStore("user_extensions", "extensions", PLUGIN_API_VERSION, False),
    ManifestStore("model_metadata", "models", MODEL_FORMAT_VERSION, False),
    ManifestStore("backtest_logs", "backtest_logs", CONFIG_VERSION, False),
    ManifestStore(
        "strategy_reports",
        "strategies/strategy_reports.json",
        CONFIG_VERSION,
        False,
    ),
    ManifestStore("installed_samples", "samples", DATA_LAYOUT_VERSION, True),
)

#: Data-home storage. These are the real market-data paths used by the local
#: readers and writers. Raw quotes and PIT inputs are append/copy facts, not
#: disposable caches; v1 declares no rebuildable store under ``data_home``.
DATA_STORES: tuple[ManifestStore, ...] = (
    ManifestStore("daily_bars", "data/bars/daily", DATA_LAYOUT_VERSION, False),
    ManifestStore("minute_bars", "data/bars/minute30", DATA_LAYOUT_VERSION, False),
    ManifestStore("index_bars", "data/bars/index", DATA_LAYOUT_VERSION, False),
    ManifestStore("index_weight", "data/index_weight", DATA_LAYOUT_VERSION, False),
    ManifestStore("index_weight_file", "data/index_weight.parquet", DATA_LAYOUT_VERSION, False),
    ManifestStore("limit_price", "data/limit_price", DATA_LAYOUT_VERSION, False),
    ManifestStore("aux_limit_price", "data/aux/limit_price", DATA_LAYOUT_VERSION, False),
    ManifestStore("aux_st_status", "data/aux/st_status", DATA_LAYOUT_VERSION, False),
    ManifestStore("aux_adj_factor", "data/aux/adj_factor", DATA_LAYOUT_VERSION, False),
    ManifestStore(
        "aux_security_history",
        "data/aux/security_history",
        DATA_LAYOUT_VERSION,
        False,
    ),
    ManifestStore("calendar", "data/calendar.parquet", DATA_LAYOUT_VERSION, False),
    ManifestStore("security_list", "data/stock_list.parquet", DATA_LAYOUT_VERSION, False),
    ManifestStore("daily_basic", "data/daily_basic.parquet", DATA_LAYOUT_VERSION, False),
    ManifestStore(
        "stock_status_pit",
        "data/stock_status_pit.parquet",
        DATA_LAYOUT_VERSION,
        False,
    ),
    ManifestStore("adj_factor_file", "data/adj_factor.parquet", DATA_LAYOUT_VERSION, False),
)


class ManifestError(RuntimeError):
    """A fresh v1 manifest could not be created without touching user data."""

    def __init__(self, state: StorageState, detail: str) -> None:
        super().__init__(detail)
        self.state = state
        self.detail = detail


def _now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _is_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        datetime.datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_nonempty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_relative_path(value: object) -> bool:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        return False
    pure = PurePosixPath(value)
    return (
        str(pure) == value
        and not pure.is_absolute()
        and all(part not in {"", ".", ".."} for part in pure.parts)
    )


def _read_payload(path: Path) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ManifestError(StorageState.UNKNOWN, "清单无法读取或不是有效 JSON") from error
    if not isinstance(payload, dict):
        raise ManifestError(StorageState.UNKNOWN, "清单顶层不是 JSON 对象")
    return payload


def _validate_store_entry(item: object) -> tuple[str, str, int, bool]:
    if not isinstance(item, dict):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "清单包含不是对象的存储声明",
        )
    kind = item.get("kind")
    path = item.get("path")
    schema_version = item.get("schema_version")
    rebuildable = item.get("rebuildable")
    if not _is_nonempty_text(kind):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "清单包含缺失或非法 kind 的存储声明",
        )
    if not _is_relative_path(path):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "清单包含非法的存储相对路径",
        )
    if type(schema_version) is not int or schema_version < 1:
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "清单包含非法的存储 schema_version",
        )
    if type(rebuildable) is not bool:
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "清单包含非法的 rebuildable 标记",
        )
    assert isinstance(kind, str) and isinstance(path, str)
    return kind, path, schema_version, rebuildable


def _validate_stores(payload: dict[str, object], expected: tuple[ManifestStore, ...]) -> None:
    raw_stores = payload.get("stores")
    if not isinstance(raw_stores, list):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "清单缺少有效的 stores 列表",
        )
    entries = [_validate_store_entry(item) for item in raw_stores]
    by_kind: dict[str, tuple[str, str, int, bool]] = {}
    for entry in entries:
        if entry[0] in by_kind:
            raise ManifestError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                "清单包含重复的存储 kind",
            )
        by_kind[entry[0]] = entry

    expected_kinds = {store.kind for store in expected}
    for store in expected:
        found = by_kind.get(store.kind)
        if found is None:
            raise ManifestError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"清单缺少 v1 存储声明：{store.kind}",
            )
        if found[1:] != (store.path, store.schema_version, store.rebuildable):
            raise ManifestError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"清单的 v1 存储声明不一致：{store.kind}",
            )
    for kind, _, _, _ in entries:
        if kind not in expected_kinds:
            # An extra store declaration could later authorize deleting or
            # ignoring a real fact file, so it is part of the strict contract.
            raise ManifestError(
                StorageState.VERSION_TABLE_INCONSISTENT,
                f"清单包含未知的存储声明：{kind}",
            )


def _validate_config_payload(payload: dict[str, object]) -> None:
    """Strict v1 config contract for a single parsed payload."""
    if type(payload.get("config_version")) is not int or (
        payload["config_version"] != CONFIG_VERSION
    ):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "配置清单缺少有效的 config_version",
        )
    if not _is_nonempty_text(payload.get("app_version")):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "配置清单缺少有效的 app_version",
        )
    if not _is_timestamp(payload.get("updated_at")):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "配置清单缺少有效的 updated_at",
        )
    last_migration = payload.get("last_migration")
    if not isinstance(last_migration, dict):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "配置清单缺少 last_migration 对象",
        )
    if (
        last_migration.get("name") != BASELINE_NAME
        or last_migration.get("checksum") != BASELINE_CHECKSUM
        or not _is_timestamp(last_migration.get("applied_at"))
    ):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "配置清单的 last_migration 与 v1 基线不一致",
        )
    if not is_valid_profile_id(payload.get(PROFILE_ID_KEY)):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "配置清单缺少有效的 profile 标识",
        )
    _validate_stores(payload, CONFIG_STORES)


def _validate_data_payload(payload: dict[str, object]) -> None:
    """Strict v1 data-layout contract for a single parsed payload."""
    if type(payload.get("data_layout_version")) is not int or (
        payload["data_layout_version"] != DATA_LAYOUT_VERSION
    ):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "数据清单缺少有效的 data_layout_version",
        )
    if not _is_nonempty_text(payload.get("app_version")):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "数据清单缺少有效的 app_version",
        )
    if not _is_timestamp(payload.get("updated_at")):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "数据清单缺少有效的 updated_at",
        )
    if not is_valid_profile_id(payload.get(PROFILE_ID_KEY)):
        raise ManifestError(
            StorageState.VERSION_TABLE_INCONSISTENT,
            "数据清单缺少有效的 profile 标识",
        )
    _validate_stores(payload, DATA_STORES)


def _payload_inspection(
    payload: object,
    *,
    version_key: str,
    supported_version: int,
    newer_state: StorageState,
    validator: Callable[[dict[str, object]], None],
) -> ManifestInspection:
    version = inspect_manifest_payload(
        payload,
        version_key=version_key,
        supported_version=supported_version,
        newer_state=newer_state,
    )
    if version.state is not StorageState.CURRENT or not isinstance(payload, dict):
        return version
    try:
        validator(payload)
    except ManifestError as error:
        return ManifestInspection(error.state, version.version, error.detail)
    return version


def inspect_config_payload(payload: object) -> ManifestInspection:
    """Strictly inspect one already-parsed config manifest payload."""
    return _payload_inspection(
        payload,
        version_key="config_version",
        supported_version=CONFIG_VERSION,
        newer_state=StorageState.CONFIG_NEWER,
        validator=_validate_config_payload,
    )


def inspect_data_payload(payload: object) -> ManifestInspection:
    """Strictly inspect one already-parsed data manifest payload."""
    return _payload_inspection(
        payload,
        version_key="data_layout_version",
        supported_version=DATA_LAYOUT_VERSION,
        newer_state=StorageState.DATA_LAYOUT_NEWER,
        validator=_validate_data_payload,
    )


def _verify_config_payload(payload: dict[str, object]) -> None:
    inspection = inspect_config_payload(payload)
    if inspection.state is not StorageState.CURRENT:
        raise ManifestError(inspection.state, "配置清单版本不可用")


def _verify_data_payload(payload: dict[str, object]) -> None:
    inspection = inspect_data_payload(payload)
    if inspection.state is not StorageState.CURRENT:
        raise ManifestError(inspection.state, "数据清单版本不可用")


def verify_config_manifest(path: str | Path) -> ManifestInspection:
    """Validate an existing config manifest read-only.

    The file is read once. Version thresholds come from
    :mod:`quantide.data.schema_guard`; same-version manifests must also agree
    with the frozen v1 storage facts.
    """
    document = read_manifest_document(path)
    if document.problem is not None:
        raise ManifestError(document.problem.state, "配置清单不可用")
    inspection = inspect_config_payload(document.payload)
    if inspection.state is not StorageState.CURRENT:
        raise ManifestError(inspection.state, "配置清单不可用")
    return inspection


def verify_data_manifest(path: str | Path) -> ManifestInspection:
    """Validate an existing data manifest read-only.

    The file is read once. Version thresholds come from
    :mod:`quantide.data.schema_guard`; same-version manifests must also agree
    with the frozen v1 storage facts.
    """
    document = read_manifest_document(path)
    if document.problem is not None:
        raise ManifestError(document.problem.state, "数据清单不可用")
    inspection = inspect_data_payload(document.payload)
    if inspection.state is not StorageState.CURRENT:
        raise ManifestError(inspection.state, "数据清单不可用")
    return inspection


def build_config_manifest(
    *,
    app_version: str | None = None,
    updated_at: str | None = None,
    profile_id: str | None = None,
) -> dict[str, object]:
    """Return the v1 config manifest payload without touching the filesystem."""
    timestamp = updated_at or _now()
    return {
        "config_version": CONFIG_VERSION,
        "app_version": app_version or get_runtime_version(),
        "updated_at": timestamp,
        "last_migration": {
            "name": BASELINE_NAME,
            "checksum": BASELINE_CHECKSUM,
            "applied_at": timestamp,
        },
        PROFILE_ID_KEY: new_profile_id() if profile_id is None else profile_id,
        "stores": [store.as_dict() for store in CONFIG_STORES],
    }


def build_data_manifest(
    *,
    app_version: str | None = None,
    updated_at: str | None = None,
    profile_id: str | None = None,
) -> dict[str, object]:
    """Return the v1 data manifest payload without touching the filesystem."""
    timestamp = updated_at or _now()
    return {
        "data_layout_version": DATA_LAYOUT_VERSION,
        "app_version": app_version or get_runtime_version(),
        "updated_at": timestamp,
        PROFILE_ID_KEY: new_profile_id() if profile_id is None else profile_id,
        "stores": [store.as_dict() for store in DATA_STORES],
    }


def _external_target(path: str | Path) -> Path:
    try:
        return external_runtime_path(path)
    except ValueError as error:
        raise ManifestError(StorageState.UNKNOWN, "清单目标必须位于源码树之外，拒绝写入") from error


def _has_any_file(root: Path) -> bool:
    try:
        entries = tuple(root.iterdir())
    except OSError:
        return True
    for entry in entries:
        if entry.is_symlink() or entry.is_file():
            return True
        if entry.is_dir() and _has_any_file(entry):
            return True
    return False


def _is_v1_manifest_file(entry: Path) -> bool:
    if entry.name == CONFIG_MANIFEST_NAME:
        verify_config_manifest(entry)
        return True
    if entry.name == DATA_MANIFEST_NAME:
        verify_data_manifest(entry)
        return True
    return False


def _is_empty_lock_file(entry: Path) -> bool:
    if not entry.name.endswith(".lock") or entry.is_symlink() or not entry.is_file():
        return False
    try:
        return entry.stat().st_size == 0
    except OSError:
        return False


def _is_verified_v1_database(entry: Path) -> bool:
    inspection = inspect_database(
        entry,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=BASELINE_VERSION,
    )
    if inspection.state is StorageState.CURRENT and inspection.checksums_verified:
        return True
    raise ManifestError(
        StorageState.UNKNOWN,
        "配置目录已有数据库但不是已验证的 v1 基线，拒绝写清单",
    )


_BOOTSTRAP_FILE_NAMES = frozenset({".session-key", ".session-key.lock", ".quantide.pid"})
_SERVICE_LOG_FILES = frozenset({"service.log", "service-error.log"})


def is_service_log_scaffolding(entry: Path) -> bool:
    """Return whether ``entry`` is the host service's own ``logs`` directory.

    macOS launchd creates ``<config_home>/logs/service.log`` and
    ``service-error.log`` before the application process starts on a fresh
    install. Only a real (non-symlink) ``logs`` directory containing nothing
    other than those exact regular log files qualifies.
    """
    if entry.name != "logs" or entry.is_symlink() or not entry.is_dir():
        return False
    try:
        children = tuple(entry.iterdir())
    except OSError:
        return False
    return all(
        child.name in _SERVICE_LOG_FILES and not child.is_symlink() and child.is_file()
        for child in children
    )


def _is_bootstrap_scaffolding(entry: Path) -> bool:
    if is_service_log_scaffolding(entry):
        return True
    if entry.name not in _BOOTSTRAP_FILE_NAMES:
        return False
    if entry.is_symlink() or not entry.is_file():
        return False
    return True


def _is_fresh_compatible_entry(entry: Path) -> bool:
    if entry.is_symlink():
        return False
    if entry.name == "quantide.db" and entry.is_file():
        return _is_verified_v1_database(entry)
    if _is_v1_manifest_file(entry) or _is_empty_lock_file(entry):
        return True
    if _is_bootstrap_scaffolding(entry):
        return True
    return entry.is_dir() and not _has_any_file(entry)


def _check_fresh_directory(target: Path) -> None:
    """Refuse to add a v1 manifest to a directory that already holds a profile.

    A verified v1 database, the other kind of verified v1 manifest and empty
    lock files are part of a controlled fresh profile. Any other file or
    non-empty directory means this is not a brand-new environment.
    """
    try:
        entries = tuple(target.parent.iterdir())
    except OSError as error:
        raise ManifestError(StorageState.UNKNOWN, "清单目录无法读取，拒绝写入") from error
    if any(
        entry.name != target.name and not _is_fresh_compatible_entry(entry) for entry in entries
    ):
        raise ManifestError(
            StorageState.UNKNOWN,
            "目标目录已有内容，不能当作全新环境写 v1 清单",
        )


def _write_staging(staging: Path, payload: dict[str, object]) -> None:
    descriptor = os.open(
        staging,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def _publish_json(
    target: Path,
    payload: dict[str, object],
    validator: Callable[[dict[str, object]], None],
) -> None:
    staging = target.with_name(f".{target.name}.v1-{uuid.uuid4().hex}.tmp")
    try:
        try:
            _write_staging(staging, payload)
        except OSError as error:
            raise ManifestError(StorageState.UNKNOWN, "清单写入失败，未发布任何文件") from error
        validator(_read_payload(staging))
        try:
            os.link(staging, target)
        except FileExistsError as error:
            raise ManifestError(
                StorageState.UNKNOWN,
                "清单目标在写入期间被其他进程创建，拒绝覆盖",
            ) from error
        except OSError as error:
            raise ManifestError(
                StorageState.UNKNOWN,
                "平台不支持原子且不覆盖的清单发布方式，拒绝写入",
            ) from error
        _fsync_directory(target.parent)
    finally:
        staging.unlink(missing_ok=True)


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def create_config_manifest(
    path: str | Path,
    *,
    app_version: str | None = None,
    updated_at: str | None = None,
    profile_id: str | None = None,
) -> Path:
    """Create a v1 config manifest at an explicit external new target.

    An independent artifact receives its own random ``profile_id`` unless one
    is supplied. Single-manifest verification cannot pair config with data; use
    :func:`quantide.migrations.profile.inspect_production_profile` for the full
    check that requires matching identifiers.
    """
    target = _external_target(path)
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_file():
            raise ManifestError(StorageState.UNKNOWN, "清单目标已存在且不是普通文件，拒绝覆盖")
        verify_config_manifest(target)
        return target
    if not target.parent.is_dir():
        raise ManifestError(StorageState.UNKNOWN, "清单目录不存在，不自动创建")
    _check_fresh_directory(target)
    payload = build_config_manifest(
        app_version=app_version, updated_at=updated_at, profile_id=profile_id
    )
    _validate_config_payload(payload)
    _publish_json(target, payload, _verify_config_payload)
    return target


def create_data_manifest(
    path: str | Path,
    *,
    app_version: str | None = None,
    updated_at: str | None = None,
    profile_id: str | None = None,
) -> Path:
    """Create a v1 data manifest at an explicit external new target.

    An independent artifact receives its own random ``profile_id`` unless one
    is supplied. Single-manifest verification cannot pair config with data; use
    :func:`quantide.migrations.profile.inspect_production_profile` for the full
    check that requires matching identifiers.
    """
    target = _external_target(path)
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_file():
            raise ManifestError(StorageState.UNKNOWN, "清单目标已存在且不是普通文件，拒绝覆盖")
        verify_data_manifest(target)
        return target
    if not target.parent.is_dir():
        raise ManifestError(StorageState.UNKNOWN, "清单目录不存在，不自动创建")
    _check_fresh_directory(target)
    payload = build_data_manifest(
        app_version=app_version, updated_at=updated_at, profile_id=profile_id
    )
    _validate_data_payload(payload)
    _publish_json(target, payload, _verify_data_payload)
    return target


__all__ = [
    "CONFIG_MANIFEST_NAME",
    "CONFIG_STORES",
    "DATA_MANIFEST_NAME",
    "DATA_STORES",
    "PROFILE_ID_KEY",
    "ManifestError",
    "ManifestStore",
    "build_config_manifest",
    "build_data_manifest",
    "create_config_manifest",
    "create_data_manifest",
    "is_valid_profile_id",
    "new_profile_id",
    "verify_config_manifest",
    "verify_data_manifest",
]
