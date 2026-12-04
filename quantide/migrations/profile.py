"""One read-only production profile check for startup and CLI callers.

This is the single full-profile entry point. It reads the database and both
manifests once, verifies the real v1 business schema with the frozen baseline,
applies the strict config/data manifest contracts, and only then reports
``CURRENT``. A version marker alone can never make a profile ``CURRENT``.

The check never creates, rewrites or upgrades anything. It does not touch user
configuration, does not echo manifest values, and does not use manifest store
declarations to authorize deleting or ignoring fact files.

The non-sensitive ``profile_id`` pairs the config and data manifests only. The
SQLite database is validated as a real v1 database but is not itself bound to
that identifier in this slice; replacing a standalone database with another
valid v1 file is not detected here. Backup/restore, online consistency and
security attestation are out of scope.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from quantide.data.schema_guard import (
    ManifestDocument,
    ManifestInspection,
    ProfilePaths,
    SchemaInspection,
    StorageInspection,
    StorageState,
    combine_profile_inspections,
    inspect_connection,
    inspect_database_with_connection,
    read_manifest_document,
)
from quantide.migrations.baseline import (
    BASELINE_VERSION,
    PRODUCTION_REGISTRY,
    BaselineError,
    verify_v1_schema,
)
from quantide.migrations.manifests import (
    PROFILE_ID_KEY,
    inspect_config_payload,
    inspect_data_payload,
    is_valid_profile_id,
)

_CONFIG_KEYS = frozenset(
    {
        "config_version",
        "app_version",
        "updated_at",
        "last_migration",
        PROFILE_ID_KEY,
        "stores",
    }
)
_DATA_KEYS = frozenset(
    {"data_layout_version", "app_version", "updated_at", PROFILE_ID_KEY, "stores"}
)


class ProfileError(RuntimeError):
    """A production profile is not safe to use as ``CURRENT``."""

    def __init__(self, inspection: StorageInspection) -> None:
        super().__init__(inspection.detail or inspection.state.value)
        self.inspection = inspection
        self.state = inspection.state
        self.detail = inspection.detail


def _profile_ids_match(config_document: ManifestDocument, data_document: ManifestDocument) -> bool:
    """Whether both manifests carry the same valid pairing identifier."""
    if config_document.payload is None or data_document.payload is None:
        return False
    config_id = config_document.payload.get(PROFILE_ID_KEY)
    data_id = data_document.payload.get(PROFILE_ID_KEY)
    return is_valid_profile_id(config_id) and is_valid_profile_id(data_id) and config_id == data_id


def _unknown_field_warning(
    document: ManifestDocument,
    known: frozenset[str],
    label: str,
) -> str | None:
    """Warn about preserved unknown fields without echoing names or values."""
    if document.payload is None or set(document.payload) <= known:
        return None
    return f"{label}清单保留未识别的顶层字段"


def inspect_connection_strict(connection: sqlite3.Connection) -> SchemaInspection:
    """Verify version facts plus the frozen v1 business schema on a live connection."""
    inspection = inspect_connection(
        connection,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_version=BASELINE_VERSION,
    )
    if inspection.state is not StorageState.CURRENT:
        return inspection
    try:
        verify_v1_schema(connection)
    except BaselineError as error:
        return SchemaInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            inspection.user_version,
            inspection.migration_version,
            inspection.latest_migration,
            f"v1 业务结构校验失败：{error.detail}",
            checksums_verified=inspection.checksums_verified,
        )
    return inspection


def _inspect_database_strict(path: str | Path) -> SchemaInspection:
    """Open the database once and verify version facts plus the v1 schema."""
    return inspect_database_with_connection(path, inspect_connection_strict)


def _inspect_manifest_strict(
    document: ManifestDocument,
    inspector: Callable[[object], ManifestInspection],
) -> ManifestInspection:
    if document.problem is not None:
        return document.problem
    return inspector(document.payload)


def _combine_profile(
    database: SchemaInspection,
    config_document: ManifestDocument,
    data_document: ManifestDocument,
    paths: ProfilePaths,
) -> StorageInspection:
    """Combine one database inspection with both manifest documents."""
    config = _inspect_manifest_strict(config_document, inspect_config_payload)
    data = _inspect_manifest_strict(data_document, inspect_data_payload)
    result = combine_profile_inspections(database, config, data, paths)
    if result.state is not StorageState.CURRENT:
        return result
    if not _profile_ids_match(config_document, data_document):
        return StorageInspection(
            StorageState.VERSION_TABLE_INCONSISTENT,
            result.database,
            result.config,
            result.data,
            "配置清单与数据清单的 profile 标识缺失或不一致",
        )
    if not result.checksums_verified:
        return StorageInspection(
            StorageState.UNKNOWN,
            result.database,
            result.config,
            result.data,
            "已应用迁移历史未通过校验，不能报告 CURRENT",
        )
    warnings = [
        warning
        for warning in (
            _unknown_field_warning(config_document, _CONFIG_KEYS, "配置"),
            _unknown_field_warning(data_document, _DATA_KEYS, "数据"),
        )
        if warning is not None
    ]
    if warnings:
        return StorageInspection(
            StorageState.CURRENT,
            result.database,
            result.config,
            result.data,
            "；".join(warnings),
        )
    return result


def inspect_production_profile(
    db_path: str | Path,
    *,
    config_manifest_path: str | Path | None,
    data_manifest_path: str | Path | None,
    config_dir: str | Path | None = None,
    data_home: str | Path | None = None,
) -> StorageInspection:
    """Return the full read-only compatibility state of a production profile.

    ``CURRENT`` is returned only when all of the following hold, evaluated from
    a single read of each input:

    - the database is a readable v1 file with no unmerged sidecars;
    - ``schema_migrations`` and ``PRAGMA user_version`` agree and the applied
      history matches the real production registry checksums;
    - the frozen v1 business tables, columns, keys, foreign-key semantics and
      indexes are intact;
    - both manifests pass the strict v1 payload contract, including store
      kinds, relative paths and fact/cache classification;
    - both manifests carry the same non-sensitive ``profile_id``, so a config
      home can never be paired with another profile's data home.

    Any other outcome is fail-closed and never ``CURRENT``. This function does
    not create, rewrite, migrate or adopt anything.
    """
    database = _inspect_database_strict(db_path)
    config_document = read_manifest_document(config_manifest_path)
    data_document = read_manifest_document(data_manifest_path)
    return _combine_profile(
        database,
        config_document,
        data_document,
        ProfilePaths(
            db_path,
            config_manifest_path,
            data_manifest_path,
            config_dir,
            data_home,
        ),
    )


def inspect_production_profile_with_connection(
    connection: sqlite3.Connection,
    *,
    db_path: str | Path,
    config_manifest_path: str | Path | None,
    data_manifest_path: str | Path | None,
    config_dir: str | Path | None = None,
    data_home: str | Path | None = None,
) -> StorageInspection:
    """Inspect a profile through an already-open live connection.

    This exists for an in-process caller that reuses a database the singleton
    already opened. The live connection is still validated for version,
    checksums and the frozen v1 schema, and both manifests must still pair and
    pass their strict contracts; a path alone is never accepted.
    """
    database = inspect_connection_strict(connection)
    config_document = read_manifest_document(config_manifest_path)
    data_document = read_manifest_document(data_manifest_path)
    return _combine_profile(
        database,
        config_document,
        data_document,
        ProfilePaths(
            db_path,
            config_manifest_path,
            data_manifest_path,
            config_dir,
            data_home,
        ),
    )


def require_current_profile(
    db_path: str | Path,
    *,
    config_manifest_path: str | Path | None,
    data_manifest_path: str | Path | None,
    config_dir: str | Path | None = None,
    data_home: str | Path | None = None,
) -> StorageInspection:
    """Return the profile inspection or raise :class:`ProfileError`."""
    inspection = inspect_production_profile(
        db_path,
        config_manifest_path=config_manifest_path,
        data_manifest_path=data_manifest_path,
        config_dir=config_dir,
        data_home=data_home,
    )
    if inspection.state is not StorageState.CURRENT:
        raise ProfileError(inspection)
    return inspection


def paired_profile_id(
    config_manifest_path: str | Path | None,
    data_manifest_path: str | Path | None,
) -> str | None:
    """Return the strictly paired profile id from the two real manifests.

    Both manifests must pass their strict payload contracts and carry the same
    valid non-sensitive identifier. A copyable metadata field or a standalone
    JSON file is never consulted; any mismatch, malformed payload or read error
    returns ``None``.
    """
    config_document = read_manifest_document(config_manifest_path)
    data_document = read_manifest_document(data_manifest_path)
    for document, inspector in (
        (config_document, inspect_config_payload),
        (data_document, inspect_data_payload),
    ):
        if _inspect_manifest_strict(document, inspector).state is not StorageState.CURRENT:
            return None
    if not _profile_ids_match(config_document, data_document):
        return None
    payload = config_document.payload
    if payload is None:
        return None
    value = payload.get(PROFILE_ID_KEY)
    return value if isinstance(value, str) else None


__all__ = [
    "ProfileError",
    "inspect_connection_strict",
    "inspect_production_profile",
    "inspect_production_profile_with_connection",
    "paired_profile_id",
    "require_current_profile",
]
