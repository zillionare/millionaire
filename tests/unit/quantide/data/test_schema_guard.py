"""Read-only schema and manifest checks must never mutate the inspected profile."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from quantide.data.schema_guard import (
    StorageState,
    inspect_config_manifest,
    inspect_connection,
    inspect_data_manifest,
    inspect_database,
    inspect_manifest,
    inspect_storage,
)

BASELINE_CHECKSUM = "sha256:baseline-checksum"


def _create_versioned_db(
    path: Path,
    *,
    migrations: tuple[tuple[int, str, str], ...] = ((1, "v1_baseline", BASELINE_CHECKSUM),),
    user_version: int | None = None,
    with_orders: bool = True,
) -> None:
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
        if with_orders:
            connection.execute("CREATE TABLE orders (id TEXT PRIMARY KEY, symbol TEXT)")
        for version, name, checksum in migrations:
            connection.execute(
                "INSERT INTO schema_migrations "
                "(version, name, checksum, applied_at, app_version) "
                "VALUES (?, ?, ?, ?, ?)",
                (version, name, checksum, "2026-12-03T00:00:00+08:00", "0.6.0"),
            )
        if user_version is None:
            user_version = migrations[-1][0] if migrations else 0
        connection.execute(f"PRAGMA user_version = {user_version}")
        connection.commit()
    finally:
        connection.close()


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _current_manifests(tmp_path: Path) -> tuple[Path, Path]:
    config = tmp_path / "config_manifest.json"
    data = tmp_path / "data_manifest.json"
    _write_json(config, {"config_version": 1, "app_version": "0.6.0"})
    _write_json(data, {"data_layout_version": 1, "app_version": "0.6.0"})
    return config, data


def _profile_bytes(*paths: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in paths if path.exists()}


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "quantide.db"

    result = inspect_database(path)

    assert result.state is StorageState.MISSING
    assert not path.parent.exists()


def test_zero_byte_database_is_empty_candidate(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.touch()

    result = inspect_database(path)

    assert result.state is StorageState.EMPTY
    assert result.user_version is None


def test_database_without_user_objects_is_empty_candidate(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE temporary_table (id INTEGER)")
    connection.execute("DROP TABLE temporary_table")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.EMPTY


def test_current_database_requires_matching_checksum(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)

    assert (
        inspect_database(path, expected_checksums={1: BASELINE_CHECKSUM}).state
        is StorageState.CURRENT
    )


def test_checksum_mismatch_and_missing_expectation_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)

    assert (
        inspect_database(path, expected_checksums={1: "sha256:other"}).state
        is StorageState.CHECKSUM_MISMATCH
    )
    assert (
        inspect_database(path, expected_checksums={}).state
        is StorageState.CHECKSUM_MISMATCH
    )


def test_newer_database_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, migrations=((1, "v1_baseline", "a"), (2, "v2", "b")))

    result = inspect_database(path, supported_version=1)

    assert result.state is StorageState.DATABASE_NEWER
    assert result.migration_version == 2


def test_version_table_and_pragma_mismatch_is_inconsistent(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, user_version=0)

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert result.user_version == 0
    assert result.migration_version == 1


def test_non_contiguous_migration_versions_are_inconsistent(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(
        path,
        migrations=((1, "v1_baseline", "a"), (3, "v3", "b")),
    )

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT


def test_unversioned_legacy_database_stays_byte_identical(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE orders (id TEXT PRIMARY KEY, symbol TEXT)")
    connection.execute("INSERT INTO orders VALUES ('order-1', '000001.SZ')")
    connection.commit()
    connection.close()
    before = path.read_bytes()
    before_files = {item.name for item in tmp_path.iterdir()}

    result = inspect_database(path)

    assert result.state is StorageState.UNVERSIONED_LEGACY
    assert "不支持" in result.detail
    assert "adopt" in result.detail
    assert path.read_bytes() == before
    assert {item.name for item in tmp_path.iterdir()} == before_files


def test_user_table_named_sqlitex_is_not_treated_as_an_internal_object(
    tmp_path: Path,
) -> None:
    """``sqlite_%`` LIKE patterns match ``sqliteX_...``; only the literal prefix is internal."""
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE sqliteX_facts (id INTEGER PRIMARY KEY, note TEXT)")
    connection.execute("INSERT INTO sqliteX_facts (note) VALUES ('user data')")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.UNVERSIONED_LEGACY
    assert "不支持" in result.detail


def test_database_without_version_table_but_newer_user_version_is_rejected(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE legacy (id INTEGER)")
    connection.execute("PRAGMA user_version = 7")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.DATABASE_NEWER
    assert result.user_version == 7


def test_database_without_tables_but_newer_user_version_is_not_empty(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.DATABASE_NEWER
    assert result.user_version == 99


def test_database_without_version_table_but_nonzero_supported_user_version_is_unknown(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE legacy (id INTEGER)")
    connection.execute("PRAGMA user_version = 1")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.UNKNOWN

def test_unmerged_wal_is_unknown_and_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE legacy (id INTEGER)")
        writer.commit()
        assert path.with_name(path.name + "-wal").stat().st_size > 0

        result = inspect_database(path)

        assert result.state is StorageState.UNKNOWN
        assert "WAL" in result.detail
    finally:
        writer.close()


def test_inspection_does_not_create_wal_sidecars(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE legacy (id INTEGER)")
    writer.commit()
    writer.close()
    assert not path.with_name(path.name + "-wal").exists()
    before = {item.name for item in tmp_path.iterdir()}

    result = inspect_database(path)

    assert result.state is StorageState.UNVERSIONED_LEGACY
    assert {item.name for item in tmp_path.iterdir()} == before


def test_database_path_with_spaces_and_unicode_is_read_only(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "配置 目录"
    directory.mkdir()
    path = directory / "quantide 数据.db"
    _create_versioned_db(path)

    result = inspect_database(path, expected_checksums={1: BASELINE_CHECKSUM})

    assert result.state is StorageState.CURRENT
    assert not path.with_name(path.name + "-wal").exists()


def test_corrupt_database_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.write_bytes(b"this is not a sqlite database")

    result = inspect_database(path)

    assert result.state is StorageState.UNKNOWN


def test_inspect_existing_read_only_connection(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        result = inspect_connection(connection, expected_checksums={1: BASELINE_CHECKSUM})
    finally:
        connection.close()

    assert result.state is StorageState.CURRENT


def test_empty_migration_table_with_other_objects_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, migrations=(), with_orders=True)

    result = inspect_database(path)

    assert result.state is StorageState.UNKNOWN


def test_manifest_bad_json_is_unknown_without_echoing_content(tmp_path: Path) -> None:
    path = tmp_path / "config_manifest.json"
    path.write_text('{"api_key": "super-secret",', encoding="utf-8")

    result = inspect_config_manifest(path)

    assert result.state is StorageState.UNKNOWN
    assert "super-secret" not in result.detail
    assert "api_key" not in result.detail


def test_manifest_version_states(tmp_path: Path) -> None:
    path = tmp_path / "config_manifest.json"
    _write_json(path, {"config_version": 1})
    assert inspect_config_manifest(path).state is StorageState.CURRENT

    _write_json(path, {"config_version": 99})
    assert inspect_config_manifest(path).state is StorageState.CONFIG_NEWER

    _write_json(path, {"config_version": 0})
    assert inspect_config_manifest(path).state is StorageState.UNKNOWN

    _write_json(path, {"config_version": True})
    assert inspect_config_manifest(path).state is StorageState.UNKNOWN

    _write_json(path, {"config_version": "1"})
    assert inspect_config_manifest(path).state is StorageState.UNKNOWN

    _write_json(path, {})
    assert inspect_config_manifest(path).state is StorageState.UNKNOWN


def test_data_manifest_newer_state(tmp_path: Path) -> None:
    path = tmp_path / "data_manifest.json"
    _write_json(path, {"data_layout_version": 2})

    result = inspect_data_manifest(path)

    assert result.state is StorageState.DATA_LAYOUT_NEWER
    assert result.version == 2


def test_inspect_storage_all_missing_is_missing(tmp_path: Path) -> None:
    result = inspect_storage(
        tmp_path / "quantide.db",
        config_manifest_path=tmp_path / "config_manifest.json",
        data_manifest_path=tmp_path / "data_manifest.json",
    )

    assert result.state is StorageState.MISSING


def test_inspect_storage_empty_database_without_manifests_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.touch()

    result = inspect_storage(
        path,
        config_manifest_path=tmp_path / "config_manifest.json",
        data_manifest_path=tmp_path / "data_manifest.json",
    )

    assert result.state is StorageState.EMPTY


def test_inspect_storage_empty_database_but_existing_profile_content_is_unknown(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    data_home = tmp_path / "data"
    config_dir.mkdir()
    data_home.mkdir()
    (config_dir / "strategies").mkdir()
    path = config_dir / "quantide.db"
    path.touch()

    result = inspect_storage(
        path,
        config_manifest_path=config_dir / "config_manifest.json",
        data_manifest_path=data_home / "data_manifest.json",
        config_dir=config_dir,
        data_home=data_home,
    )

    assert result.state is StorageState.UNKNOWN
    assert "目录仍有其它内容" in result.detail


def test_inspect_storage_missing_database_but_existing_data_home_is_unknown(
    tmp_path: Path,
) -> None:
    data_home = tmp_path / "data"
    data_home.mkdir()
    (data_home / "bars").mkdir()

    result = inspect_storage(
        tmp_path / "config" / "quantide.db",
        config_manifest_path=tmp_path / "config" / "config_manifest.json",
        data_manifest_path=data_home / "data_manifest.json",
        config_dir=tmp_path / "config",
        data_home=data_home,
    )

    assert result.state is StorageState.UNKNOWN


def test_inspect_storage_non_directory_profile_path_is_unknown(tmp_path: Path) -> None:
    config_file = tmp_path / "config"
    config_file.write_text("not a directory", encoding="utf-8")

    result = inspect_storage(
        tmp_path / "quantide.db",
        config_manifest_path=tmp_path / "config_manifest.json",
        data_manifest_path=tmp_path / "data_manifest.json",
        config_dir=config_file,
        data_home=None,
    )

    assert result.state is StorageState.UNKNOWN


def test_inspect_storage_partial_profile_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.touch()
    config = tmp_path / "config_manifest.json"
    _write_json(config, {"config_version": 1})

    result = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=tmp_path / "data_manifest.json",
    )

    assert result.state is StorageState.UNKNOWN
    assert "部分" in result.detail


def test_inspect_storage_current_profile(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    config, data = _current_manifests(tmp_path)

    result = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
    )

    assert result.state is StorageState.CURRENT


def test_inspect_storage_never_writes_profile_files(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    config, data = _current_manifests(tmp_path)
    before = _profile_bytes(path, config, data)
    before_files = {item.name for item in tmp_path.iterdir()}

    result = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
    )

    assert result.state is StorageState.CURRENT
    assert _profile_bytes(path, config, data) == before
    assert {item.name for item in tmp_path.iterdir()} == before_files


def test_inspect_storage_reports_newer_manifest(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    config, data = _current_manifests(tmp_path)
    _write_json(data, {"data_layout_version": 2})

    result = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
    )

    assert result.state is StorageState.DATA_LAYOUT_NEWER


def test_inspect_storage_requires_manifests_for_current_database(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)

    result = inspect_storage(
        path,
        config_manifest_path=tmp_path / "config_manifest.json",
        data_manifest_path=tmp_path / "data_manifest.json",
        expected_checksums={1: BASELINE_CHECKSUM},
    )

    assert result.state is StorageState.UNKNOWN


def test_empty_migration_table_with_nonzero_user_version_is_inconsistent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, migrations=(), user_version=1)

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT


def test_older_database_requires_migration(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)

    result = inspect_database(path, supported_version=2)

    assert result.state is StorageState.MIGRATION_REQUIRED
    assert result.migration_version == 1


def test_manifest_none_is_missing(tmp_path: Path) -> None:
    result = inspect_manifest(
        None,
        version_key="config_version",
        supported_version=1,
        newer_state=StorageState.CONFIG_NEWER,
    )

    assert result.state is StorageState.MISSING


def test_inspect_storage_reports_migration_required(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    config, data = _current_manifests(tmp_path)

    result = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
        supported_db_version=2,
    )

    assert result.state is StorageState.MIGRATION_REQUIRED


def test_incomplete_migration_table_is_inconsistent(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "结构不完整" in result.detail


def test_migrations_must_start_at_the_baseline(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, migrations=((2, "v2", "b"),), user_version=2)

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT


def test_database_directory_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.mkdir()

    result = inspect_database(path)

    assert result.state is StorageState.UNKNOWN


def test_manifest_path_that_is_a_directory_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "config_manifest.json"
    path.mkdir()

    result = inspect_config_manifest(path)

    assert result.state is StorageState.UNKNOWN


def test_manifest_top_level_must_be_an_object(tmp_path: Path) -> None:
    path = tmp_path / "config_manifest.json"
    _write_json(path, [1, 2, 3])

    result = inspect_config_manifest(path)

    assert result.state is StorageState.UNKNOWN


def test_older_manifest_requires_migration(tmp_path: Path) -> None:
    path = tmp_path / "config_manifest.json"
    _write_json(path, {"config_version": 1})

    manifest = inspect_manifest(
        path,
        version_key="config_version",
        supported_version=2,
        newer_state=StorageState.CONFIG_NEWER,
    )

    assert manifest.state is StorageState.MIGRATION_REQUIRED
    assert manifest.version == 1


def test_inspect_storage_reports_inconsistent_and_checksum_states(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, user_version=0)
    config, data = _current_manifests(tmp_path)

    inconsistent = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
    )

    assert inconsistent.state is StorageState.VERSION_TABLE_INCONSISTENT

    current_path = tmp_path / "current.db"
    _create_versioned_db(current_path, user_version=1)
    checksum = inspect_storage(
        current_path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: "sha256:other"},
    )

    assert checksum.state is StorageState.CHECKSUM_MISMATCH


def test_inspect_storage_unknown_manifest_blocks_current_database(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    config, data = _current_manifests(tmp_path)
    data.write_text("not json", encoding="utf-8")

    result = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
    )

    assert result.state is StorageState.UNKNOWN


def _create_raw_migration_table(
    path: Path,
    rows: tuple[tuple[object, object, object, object, object], ...],
) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations ("
            "version, "
            "name TEXT, "
            "checksum TEXT, "
            "applied_at TEXT, "
            "app_version TEXT)"
        )
        connection.executemany(
            "INSERT INTO schema_migrations "
            "(version, name, checksum, applied_at, app_version) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    finally:
        connection.close()


def test_zero_byte_database_with_non_empty_sidecar_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    path.touch()
    sidecar = path.with_name(path.name + "-wal")
    sidecar.write_bytes(b"not empty")
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir()}

    result = inspect_database(path)

    assert result.state is StorageState.UNKNOWN
    assert "WAL" in result.detail
    assert {item.name: item.read_bytes() for item in tmp_path.iterdir()} == before


def test_checksum_is_checked_before_target_version_comparison(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path, migrations=((1, "v1_baseline", "sha256:wrong"),))

    result = inspect_database(
        path,
        expected_checksums={1: BASELINE_CHECKSUM},
        supported_version=2,
    )

    assert result.state is StorageState.CHECKSUM_MISMATCH


def test_checksums_verified_flag_reflects_available_expectations(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)

    unverified = inspect_database(path)
    verified = inspect_database(path, expected_checksums={1: BASELINE_CHECKSUM})

    assert unverified.state is StorageState.CURRENT
    assert unverified.checksums_verified is False
    assert "未校验" in unverified.detail
    assert verified.state is StorageState.CURRENT
    assert verified.checksums_verified is True
    assert verified.detail == ""


def test_invalid_migration_row_version_is_diagnosed_without_echoing_value(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_raw_migration_table(
        path,
        (("invalid-version", "v1", "checksum", "2026-12-03T00:00:00+08:00", "0.6.0"),),
    )

    file_result = inspect_database(path)
    connection = sqlite3.connect(path)
    try:
        connection_result = inspect_connection(connection)
    finally:
        connection.close()

    for result in (file_result, connection_result):
        assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
        assert "invalid-version" not in result.detail


def test_numeric_string_version_is_not_coerced_to_int(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_raw_migration_table(
        path,
        (("1", "v1", "checksum", "2026-12-03T00:00:00+08:00", "0.6.0"),),
    )

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT


def test_invalid_migration_row_types_and_missing_values_are_rejected(
    tmp_path: Path,
) -> None:
    cases = (
        (1.5, "v1", "checksum", "2026-12-03T00:00:00+08:00", "0.6.0"),
        (1, b"\x01", "checksum", "2026-12-03T00:00:00+08:00", "0.6.0"),
        (1, "v1", "", "2026-12-03T00:00:00+08:00", "0.6.0"),
        (1, "v1", "checksum", None, "0.6.0"),
        (1, "v1", "checksum", "2026-12-03T00:00:00+08:00", b"\x02"),
    )
    for index, row in enumerate(cases):
        path = tmp_path / f"quantide-{index}.db"
        _create_raw_migration_table(path, (row,))

        result = inspect_database(path)

        assert result.state is StorageState.VERSION_TABLE_INCONSISTENT


def test_continuity_check_is_bounded_by_record_count_not_version_value(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    _create_raw_migration_table(
        path,
        (
            (1, "v1", "checksum", "2026-12-03T00:00:00+08:00", "0.6.0"),
            (2_147_483_647, "huge", "checksum", "2026-12-03T00:00:00+08:00", "0.6.0"),
        ),
    )

    result = inspect_database(path)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "不连续" in result.detail


def test_empty_migration_table_with_newer_user_version_is_rejected(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE schema_migrations ("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, checksum TEXT NOT NULL, "
        "applied_at TEXT NOT NULL, app_version TEXT NOT NULL)"
    )
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()

    result = inspect_database(path)

    assert result.state is StorageState.DATABASE_NEWER


def test_storage_inspection_exposes_checksum_verification(tmp_path: Path) -> None:
    path = tmp_path / "quantide.db"
    _create_versioned_db(path)
    config, data = _current_manifests(tmp_path)

    verified = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
        expected_checksums={1: BASELINE_CHECKSUM},
    )
    unverified = inspect_storage(
        path,
        config_manifest_path=config,
        data_manifest_path=data,
    )

    assert verified.state is StorageState.CURRENT
    assert verified.checksums_verified is True
    assert verified.detail == ""
    assert unverified.state is StorageState.CURRENT
    assert unverified.checksums_verified is False
    assert "未校验" in unverified.detail


def test_inspect_storage_legacy_database_is_rejected_even_without_manifests(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quantide.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE legacy (id INTEGER)")
    connection.commit()
    connection.close()

    result = inspect_storage(
        path,
        config_manifest_path=tmp_path / "config_manifest.json",
        data_manifest_path=tmp_path / "data_manifest.json",
    )

    assert result.state is StorageState.UNVERSIONED_LEGACY
