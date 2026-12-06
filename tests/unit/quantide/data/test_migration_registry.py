"""The migration registry is immutable, contiguous and independent of storage."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState, inspect_database
from quantide.migrations import (
    Migration,
    MigrationContext,
    MigrationRegistry,
    MigrationRegistryError,
    compute_checksum,
)
from quantide.storage_versions import MIN_SUPPORTED_DB_SCHEMA

CHECKSUM_V1 = "sha256:" + "1" * 64
CHECKSUM_V2 = "sha256:" + "2" * 64
CHECKSUM_V3 = "sha256:" + "3" * 64


def _noop(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del connection, context


def _migration(
    version: int,
    name: str,
    checksum: str,
    *,
    apply=_noop,
    verify=_noop,
) -> Migration:
    return Migration(
        version=version,
        name=name,
        checksum=checksum,
        apply=apply,
        verify=verify,
    )


def _v1() -> Migration:
    return _migration(1, "v1_baseline", CHECKSUM_V1)


def _v2() -> Migration:
    return _migration(2, "v2_add_amount", CHECKSUM_V2)


def test_contiguous_registry_exposes_ordered_migrations() -> None:
    v1, v2 = _v1(), _v2()

    registry = MigrationRegistry((v1, v2))

    assert registry.migrations == (v1, v2)
    assert registry.latest_version == 2
    assert registry.get(1) is v1
    assert registry.get(2) is v2
    assert registry.get(0) is None
    assert registry.get(3) is None


def test_empty_registry_has_no_implicit_production_baseline() -> None:
    registry = MigrationRegistry()

    assert registry.migrations == ()
    assert registry.expected_checksums() == {}
    assert registry.latest_version == MIN_SUPPORTED_DB_SCHEMA - 1


def test_expected_checksums_map_versions_for_schema_guard() -> None:
    registry = MigrationRegistry((_v1(), _v2()))

    assert dict(registry.expected_checksums()) == {1: CHECKSUM_V1, 2: CHECKSUM_V2}


def test_append_returns_a_new_registry_without_mutating_the_original() -> None:
    base = MigrationRegistry((_v1(),))
    extended = base.with_migration(_v2())

    assert base is not extended
    assert base.migrations == (_v1(),)
    assert extended.migrations == (_v1(), _v2())


def test_registry_rejects_a_missing_version() -> None:
    with pytest.raises(MigrationRegistryError, match="v2"):
        MigrationRegistry((_v1(), _migration(3, "v3", CHECKSUM_V3)))


def test_registry_rejects_out_of_order_versions() -> None:
    with pytest.raises(MigrationRegistryError):
        MigrationRegistry((_v2(), _v1()))


def test_registry_rejects_duplicate_versions() -> None:
    with pytest.raises(MigrationRegistryError):
        MigrationRegistry((_v1(), _migration(1, "v1_again", CHECKSUM_V2)))


def test_registry_rejects_duplicate_names() -> None:
    with pytest.raises(MigrationRegistryError, match="v1_baseline"):
        MigrationRegistry((_v1(), _migration(2, "v1_baseline", CHECKSUM_V2)))


@pytest.mark.parametrize(
    "version",
    [0, -1, True, False, 1.0, "1", None],
)
def test_registry_rejects_non_positive_or_non_integer_versions(version: object) -> None:
    with pytest.raises(MigrationRegistryError):
        MigrationRegistry(
            (
                Migration(
                    version=version,  # type: ignore[arg-type]
                    name="v1_baseline",
                    checksum=CHECKSUM_V1,
                    apply=_noop,
                    verify=_noop,
                ),
            )
        )


@pytest.mark.parametrize(
    "checksum",
    [
        "",
        "sha256:",
        "sha256:baseline-checksum",
        "sha256:" + "A" * 64,
        "sha256:" + "a" * 63,
        "sha256:" + "a" * 65,
        "md5:" + "a" * 64,
        "a" * 64,
        "sha256:" + "g" * 64,
        None,
    ],
)
def test_registry_rejects_non_sha256_checksums(checksum: object) -> None:
    with pytest.raises(MigrationRegistryError):
        MigrationRegistry(
            (
                Migration(
                    version=1,
                    name="v1_baseline",
                    checksum=checksum,  # type: ignore[arg-type]
                    apply=_noop,
                    verify=_noop,
                ),
            )
        )


@pytest.mark.parametrize("name", ["", "   ", None, 1])
def test_registry_rejects_invalid_names(name: object) -> None:
    with pytest.raises(MigrationRegistryError):
        MigrationRegistry(
            (
                Migration(
                    version=1,
                    name=name,  # type: ignore[arg-type]
                    checksum=CHECKSUM_V1,
                    apply=_noop,
                    verify=_noop,
                ),
            )
        )


def test_registry_rejects_non_callable_steps() -> None:
    with pytest.raises(MigrationRegistryError):
        MigrationRegistry(
            (
                Migration(
                    version=1,
                    name="v1_baseline",
                    checksum=CHECKSUM_V1,
                    apply=None,  # type: ignore[arg-type]
                    verify=_noop,
                ),
            )
        )


def test_compute_checksum_matches_hashlib_and_fixed_format() -> None:
    expected = "sha256:" + hashlib.sha256(b"payload").hexdigest()

    assert compute_checksum("pay", b"load") == expected
    assert compute_checksum(b"payload") == expected
    assert compute_checksum("payload").startswith("sha256:")
    assert len(compute_checksum("payload")) == len("sha256:") + 64


def test_registry_operations_do_not_touch_disk(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    registry = MigrationRegistry((_v1(),))

    registry.expected_checksums()
    registry.with_migration(_v2()).expected_checksums()

    assert list(tmp_path.iterdir()) == []


def _write_v1_database(path: Path, checksum: str = CHECKSUM_V1) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "checksum TEXT NOT NULL, "
            "applied_at TEXT NOT NULL, "
            "app_version TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (?, ?, ?, ?, ?)",
            (1, "v1_baseline", checksum, "2026-12-03T00:00:00+08:00", "0.6.0"),
        )
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    finally:
        connection.close()


def test_registry_checksums_are_accepted_by_schema_guard(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _write_v1_database(path)
    registry = MigrationRegistry((_v1(),))

    result = inspect_database(path, expected_checksums=registry.expected_checksums())

    assert result.state is StorageState.CURRENT
    assert result.checksums_verified is True


def test_registry_detects_a_tampered_applied_checksum(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _write_v1_database(path, checksum=CHECKSUM_V2)
    registry = MigrationRegistry((_v1(),))

    result = inspect_database(path, expected_checksums=registry.expected_checksums())

    assert result.state is StorageState.CHECKSUM_MISMATCH
    assert result.checksums_verified is False
