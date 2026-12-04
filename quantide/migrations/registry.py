"""Immutable, forward-only registry of SQLite migrations.

The registry owns the canonical version -> checksum mapping that read-only
storage checks pass to ``quantide.data.schema_guard``. A checksum is a fixed
``sha256:<64 lowercase hex>`` digest; :func:`compute_checksum` derives one from
ordered source or step chunks so migrations never hand-maintain a loose digest.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from quantide.storage_versions import MIN_SUPPORTED_DB_SCHEMA

MIGRATION_CHECKSUM_PREFIX = "sha256:"
_CHECKSUM_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class MigrationContext:
    """Execution context passed to a migration's apply and verify steps."""

    app_version: str
    config_dir: str
    data_home: str
    backup_dir: str
    dry_run: bool = False


MigrationStep = Callable[[sqlite3.Connection, MigrationContext], None]


@dataclass(frozen=True)
class Migration:
    """One immutable migration definition."""

    version: int
    name: str
    checksum: str
    apply: MigrationStep
    verify: MigrationStep


class MigrationRegistryError(ValueError):
    """A migration registry definition is invalid."""


def compute_checksum(*chunks: str | bytes) -> str:
    """Return the fixed SHA-256 digest of ordered source or step chunks."""
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
    return f"{MIGRATION_CHECKSUM_PREFIX}{digest.hexdigest()}"


def _require_migration(candidate: object) -> Migration:
    if not isinstance(candidate, Migration):
        raise MigrationRegistryError("注册表只能包含 Migration 记录")
    return candidate


def _validate_version(version: object, expected_version: int) -> None:
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version < MIN_SUPPORTED_DB_SCHEMA
    ):
        raise MigrationRegistryError(f"迁移版本必须是大于等于 {MIN_SUPPORTED_DB_SCHEMA} 的整数")
    if version != expected_version:
        raise MigrationRegistryError(
            f"迁移版本必须从 v{MIN_SUPPORTED_DB_SCHEMA} 开始连续；"
            f"期望 v{expected_version}，实际 v{version}"
        )


def _validate_name(name: object, seen: set[str]) -> None:
    if not isinstance(name, str) or not name.strip():
        raise MigrationRegistryError("迁移名称必须是非空字符串")
    if name in seen:
        raise MigrationRegistryError(f"迁移名称重复：{name}")


def _validate_checksum(checksum: object) -> None:
    if not isinstance(checksum, str) or _CHECKSUM_PATTERN.fullmatch(checksum) is None:
        raise MigrationRegistryError("迁移校验和必须是 sha256:<64 位小写十六进制>")


def _validate_step(step: object, label: str, version: int) -> None:
    if not callable(step):
        raise MigrationRegistryError(f"v{version} 的 {label} 步骤必须可调用")


def _validate(migrations: Iterable[Migration]) -> tuple[Migration, ...]:
    validated: list[Migration] = []
    names: set[str] = set()
    for offset, candidate in enumerate(migrations):
        migration = _require_migration(candidate)
        expected_version = MIN_SUPPORTED_DB_SCHEMA + offset
        _validate_version(migration.version, expected_version)
        _validate_name(migration.name, names)
        _validate_checksum(migration.checksum)
        _validate_step(migration.apply, "apply", migration.version)
        _validate_step(migration.verify, "verify", migration.version)
        names.add(migration.name)
        validated.append(migration)
    return tuple(validated)


@dataclass(frozen=True)
class MigrationRegistry:
    """Immutable, contiguous registry starting at ``MIN_SUPPORTED_DB_SCHEMA``.

    An empty registry is honest: it declares no production baseline. Callers
    inject test-only or future production migrations explicitly.
    """

    _migrations: tuple[Migration, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "_migrations", _validate(tuple(self._migrations)))

    @property
    def migrations(self) -> tuple[Migration, ...]:
        """Registered migrations in application order."""
        return self._migrations

    @property
    def latest_version(self) -> int:
        """Highest registered version, or the pre-baseline version when empty."""
        if not self._migrations:
            return MIN_SUPPORTED_DB_SCHEMA - 1
        return self._migrations[-1].version

    def get(self, version: int) -> Migration | None:
        """Return the migration registered for ``version``, if any."""
        if isinstance(version, bool) or not isinstance(version, int):
            return None
        offset = version - MIN_SUPPORTED_DB_SCHEMA
        if offset < 0 or offset >= len(self._migrations):
            return None
        return self._migrations[offset]

    def expected_checksums(self) -> Mapping[int, str]:
        """Return the version -> checksum mapping accepted by the schema guard."""
        return {migration.version: migration.checksum for migration in self._migrations}

    def with_migration(self, migration: Migration) -> MigrationRegistry:
        """Return a new registry with ``migration`` appended."""
        return MigrationRegistry((*self._migrations, migration))


__all__ = [
    "MIGRATION_CHECKSUM_PREFIX",
    "Migration",
    "MigrationContext",
    "MigrationRegistry",
    "MigrationRegistryError",
    "MigrationStep",
    "compute_checksum",
]
