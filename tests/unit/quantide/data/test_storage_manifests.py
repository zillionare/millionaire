"""Explicit v1 config/data manifests and their non-overwriting writers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from quantide.data.schema_guard import (
    StorageState,
    inspect_config_manifest,
    inspect_data_manifest,
    inspect_storage,
)
from quantide.migrations import (
    BASELINE_CHECKSUM,
    BASELINE_NAME,
    BASELINE_VERSION,
    PRODUCTION_REGISTRY,
    BaselineError,
    ManifestError,
    create_config_manifest,
    create_data_manifest,
    create_v1_database,
)
from quantide.migrations.manifests import (
    CONFIG_STORES,
    DATA_STORES,
    build_config_manifest,
    build_data_manifest,
    is_valid_profile_id,
    new_profile_id,
)

ROOT = Path(__file__).resolve().parents[4]


def _config_dir(tmp_path: Path) -> Path:
    path = tmp_path / "config"
    path.mkdir()
    return path


def _data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data-home"
    path.mkdir()
    return path


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _profile_bytes(*paths: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in paths}


def test_config_manifest_declares_v1_facts_and_relative_storage(
    tmp_path: Path,
) -> None:
    path = create_config_manifest(
        _config_dir(tmp_path) / "config_manifest.json",
        app_version="0.6.0",
        updated_at="2026-12-03T10:00:00+08:00",
    )
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["config_version"] == 1
    assert payload["app_version"] == "0.6.0"
    assert payload["updated_at"] == "2026-12-03T10:00:00+08:00"
    assert payload["last_migration"] == {
        "name": BASELINE_NAME,
        "checksum": BASELINE_CHECKSUM,
        "applied_at": "2026-12-03T10:00:00+08:00",
    }
    assert [store["kind"] for store in payload["stores"]] == [store.kind for store in CONFIG_STORES]
    assert all(not store["path"].startswith("/") for store in payload["stores"])
    facts = {store["kind"]: store["rebuildable"] for store in payload["stores"]}
    assert facts["database"] is False
    assert facts["user_factors"] is False
    assert facts["user_strategies"] is False
    assert facts["user_extensions"] is False
    assert facts["model_metadata"] is False
    assert facts["backtest_logs"] is False
    assert facts["strategy_reports"] is False
    assert facts["installed_samples"] is True
    assert inspect_config_manifest(path).state is StorageState.CURRENT


def test_data_manifest_marks_raw_market_data_as_facts(tmp_path: Path) -> None:
    path = create_data_manifest(
        _data_dir(tmp_path) / "data_manifest.json",
        app_version="0.6.0",
        updated_at="2026-12-03T10:00:00+08:00",
    )
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["data_layout_version"] == 1
    assert payload["app_version"] == "0.6.0"
    assert payload["updated_at"] == "2026-12-03T10:00:00+08:00"
    assert [store["kind"] for store in payload["stores"]] == [store.kind for store in DATA_STORES]
    assert all(store["rebuildable"] is False for store in payload["stores"])
    assert all(not store["path"].startswith("/") for store in payload["stores"])
    assert "data/bars/daily" in {store["path"] for store in payload["stores"]}
    assert inspect_data_manifest(path).state is StorageState.CURRENT


def test_v1_database_and_both_manifests_are_current(tmp_path: Path) -> None:
    config_dir = _config_dir(tmp_path)
    data_dir = _data_dir(tmp_path)
    db_path = config_dir / "quantide.db"
    create_v1_database(db_path, app_version="0.6.0")
    profile_id = new_profile_id()
    config_path = create_config_manifest(config_dir / "config_manifest.json", profile_id=profile_id)
    data_path = create_data_manifest(data_dir / "data_manifest.json", profile_id=profile_id)

    result = inspect_storage(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        config_dir=config_dir,
        data_home=data_dir,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_db_version=1,
    )

    assert result.state is StorageState.CURRENT
    assert result.checksums_verified is True


def test_half_a_profile_is_not_current(tmp_path: Path) -> None:
    config_dir = _config_dir(tmp_path)
    data_dir = _data_dir(tmp_path)
    db_path = config_dir / "quantide.db"
    create_v1_database(db_path)
    config_path = create_config_manifest(config_dir / "config_manifest.json")

    result = inspect_storage(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_dir / "data_manifest.json",
        config_dir=config_dir,
        data_home=data_dir,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_db_version=1,
    )

    assert result.state is StorageState.UNKNOWN


def test_manifest_creation_is_idempotent_and_preserves_unknown_fields(
    tmp_path: Path,
) -> None:
    path = _config_dir(tmp_path) / "config_manifest.json"
    create_config_manifest(path, app_version="0.6.0")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["future_field"] = {"kept": True}
    _write_json(path, payload)
    before = path.read_bytes()

    again = create_config_manifest(path, app_version="9.9.9")

    assert again == path
    assert path.read_bytes() == before
    assert json.loads(path.read_text(encoding="utf-8"))["future_field"] == {"kept": True}


def test_newer_config_manifest_is_refused_without_modification(
    tmp_path: Path,
) -> None:
    path = _config_dir(tmp_path) / "config_manifest.json"
    _write_json(path, {"config_version": 2, "app_version": "9.9.9"})
    before = path.read_bytes()

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(path)

    assert caught.value.state is StorageState.CONFIG_NEWER
    assert path.read_bytes() == before


def test_newer_data_manifest_is_refused_without_modification(tmp_path: Path) -> None:
    path = _data_dir(tmp_path) / "data_manifest.json"
    _write_json(path, {"data_layout_version": 2, "app_version": "9.9.9"})
    before = path.read_bytes()

    with pytest.raises(ManifestError) as caught:
        create_data_manifest(path)

    assert caught.value.state is StorageState.DATA_LAYOUT_NEWER
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "payload",
    [
        {"config_version": 0, "app_version": "0.6.0"},
        {"config_version": True, "app_version": "0.6.0"},
        {"config_version": "1", "app_version": "0.6.0"},
        {},
    ],
)
def test_bad_config_versions_are_unknown_and_not_overwritten(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    path = _config_dir(tmp_path) / "config_manifest.json"
    _write_json(path, payload)
    before = path.read_bytes()

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(path)

    assert caught.value.state is StorageState.UNKNOWN
    assert path.read_bytes() == before


def test_corrupt_manifest_diagnostic_does_not_echo_content(tmp_path: Path) -> None:
    path = _config_dir(tmp_path) / "config_manifest.json"
    path.write_text('{"token": "super-secret",', encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(path)

    assert caught.value.state is StorageState.UNKNOWN
    assert "super-secret" not in caught.value.detail
    assert "token" not in caught.value.detail
    assert path.read_bytes() == before


def test_same_version_config_manifest_with_inconsistent_fields_is_refused(
    tmp_path: Path,
) -> None:
    path = _config_dir(tmp_path) / "config_manifest.json"
    payload = build_config_manifest(app_version="0.6.0", updated_at="2026-12-03T10:00:00+08:00")
    payload["last_migration"] = {
        "name": BASELINE_NAME,
        "checksum": "sha256:" + "0" * 64,
        "applied_at": "2026-12-03T10:00:00+08:00",
    }
    _write_json(path, payload)
    before = path.read_bytes()

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "0" * 64 not in caught.value.detail
    assert path.read_bytes() == before


def test_same_version_data_manifest_with_fact_marked_rebuildable_is_refused(
    tmp_path: Path,
) -> None:
    path = _data_dir(tmp_path) / "data_manifest.json"
    payload = build_data_manifest(app_version="0.6.0", updated_at="2026-12-03T10:00:00+08:00")
    for store in payload["stores"]:  # type: ignore[union-attr]
        if store["kind"] == "daily_bars":
            store["rebuildable"] = True
    _write_json(path, payload)
    before = path.read_bytes()

    with pytest.raises(ManifestError) as caught:
        create_data_manifest(path)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert path.read_bytes() == before


def test_data_manifest_rejects_absolute_and_parent_paths(tmp_path: Path) -> None:
    path = _data_dir(tmp_path) / "data_manifest.json"
    payload = build_data_manifest(app_version="0.6.0", updated_at="2026-12-03T10:00:00+08:00")
    stores = payload["stores"]
    assert isinstance(stores, list)
    stores[0]["path"] = "/etc/passwd"
    _write_json(path, payload)
    before = path.read_bytes()

    with pytest.raises(ManifestError):
        create_data_manifest(path)

    assert path.read_bytes() == before


def test_manifest_creation_rejects_a_source_checkout_target(tmp_path: Path) -> None:
    target = ROOT / ".should-not-create-config-manifest.json"

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(target)

    assert "源码树" in caught.value.detail
    assert not target.exists()


def test_manifest_creation_rejects_a_symlink_alias_to_the_checkout(
    tmp_path: Path,
) -> None:
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(ROOT, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable for this Windows account")

    with pytest.raises(ManifestError) as caught:
        create_data_manifest(alias / ".should-not-create-data-manifest.json")

    assert "源码树" in caught.value.detail
    assert not (ROOT / ".should-not-create-data-manifest.json").exists()


def test_manifest_creation_refuses_a_missing_parent_without_creating_it(
    tmp_path: Path,
) -> None:
    target = tmp_path / "missing" / "config_manifest.json"

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(target)

    assert "目录不存在" in caught.value.detail
    assert not target.parent.exists()


def test_manifest_creation_refuses_an_existing_profile_directory(
    tmp_path: Path,
) -> None:
    directory = _config_dir(tmp_path)
    (directory / "strategy_runtimes.json").write_text("{}", encoding="utf-8")
    target = directory / "config_manifest.json"

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(target)

    assert caught.value.state is StorageState.UNKNOWN
    assert "全新环境" in caught.value.detail
    assert not target.exists()


def test_manifest_creation_refuses_a_legacy_database_in_the_config_dir(
    tmp_path: Path,
) -> None:
    import sqlite3

    directory = _config_dir(tmp_path)
    connection = sqlite3.connect(directory / "quantide.db")
    try:
        connection.execute("CREATE TABLE orders (id TEXT PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    target = directory / "config_manifest.json"

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(target)

    assert caught.value.state is StorageState.UNKNOWN
    assert "已验证的 v1" in caught.value.detail
    assert not target.exists()


def test_manifest_creation_allows_a_verified_v1_database_in_the_config_dir(
    tmp_path: Path,
) -> None:
    directory = _config_dir(tmp_path)
    create_v1_database(directory / "quantide.db")

    path = create_config_manifest(directory / "config_manifest.json")

    assert path.exists()


def test_manifest_creation_allows_an_empty_stale_lock_file(tmp_path: Path) -> None:
    directory = _config_dir(tmp_path)
    (directory / "migration.lock").touch()

    path = create_config_manifest(directory / "config_manifest.json")

    assert path.exists()


def test_data_manifest_creation_refuses_an_existing_market_directory(
    tmp_path: Path,
) -> None:
    directory = _data_dir(tmp_path)
    bars = directory / "data" / "bars" / "daily"
    bars.mkdir(parents=True)
    (bars / "part-0.parquet").write_bytes(b"legacy-bars")
    target = directory / "data_manifest.json"

    with pytest.raises(ManifestError) as caught:
        create_data_manifest(target)

    assert caught.value.state is StorageState.UNKNOWN
    assert "全新环境" in caught.value.detail
    assert not target.exists()
    assert (bars / "part-0.parquet").read_bytes() == b"legacy-bars"


def test_manifest_write_failure_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.manifests as manifests

    directory = _config_dir(tmp_path)
    target = directory / "config_manifest.json"

    def fail_writer(staging: Path, payload: dict[str, object]) -> None:
        staging.write_text('{"partial":', encoding="utf-8")
        raise OSError("simulated write failure")

    monkeypatch.setattr(manifests, "_write_staging", fail_writer)

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(target)

    assert caught.value.state is StorageState.UNKNOWN
    assert "未发布" in caught.value.detail
    assert not target.exists()
    assert sorted(item.name for item in directory.iterdir()) == []


def test_publish_refuses_when_hard_links_are_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    import quantide.migrations.manifests as manifests

    directory = _config_dir(tmp_path)
    target = directory / "data_manifest.json"

    def unavailable(source, destination):
        raise OSError(errno.ENOTSUP, "hard links unavailable")

    monkeypatch.setattr(manifests.os, "link", unavailable)

    with pytest.raises(ManifestError) as caught:
        create_data_manifest(target)

    assert caught.value.state is StorageState.UNKNOWN
    assert "原子" in caught.value.detail
    assert not target.exists()
    assert sorted(item.name for item in directory.iterdir()) == []


def test_publish_does_not_delete_a_rival_file_on_link_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.migrations.manifests as manifests

    directory = _config_dir(tmp_path)
    target = directory / "data_manifest.json"
    rival_bytes = b"rival-owned-bytes"

    def file_exists(source, destination):
        Path(destination).write_bytes(rival_bytes)
        raise FileExistsError(17, "file exists", destination)

    monkeypatch.setattr(manifests.os, "link", file_exists)

    with pytest.raises(ManifestError) as caught:
        create_data_manifest(target)

    assert "拒绝覆盖" in caught.value.detail
    assert target.read_bytes() == rival_bytes
    assert sorted(item.name for item in directory.iterdir()) == ["data_manifest.json"]


def test_manifest_payloads_contain_no_absolute_paths_or_secrets(
    tmp_path: Path,
) -> None:
    config_payload = build_config_manifest(
        app_version="0.6.0", updated_at="2026-12-03T10:00:00+08:00"
    )
    data_payload = build_data_manifest(app_version="0.6.0", updated_at="2026-12-03T10:00:00+08:00")
    encoded = json.dumps([config_payload, data_payload], ensure_ascii=False)

    for secret in ("token", "password", "api_key", "secret"):
        assert secret not in encoded.lower()
    assert str(tmp_path) not in encoded
    for payload in (config_payload, data_payload):
        assert is_valid_profile_id(payload["profile_id"])
        stores = payload["stores"]
        assert isinstance(stores, list)
        for store in stores:
            assert not Path(store["path"]).is_absolute()
            assert ".." not in Path(store["path"]).parts


def test_manifest_v1_identity_is_pinned_to_the_frozen_baseline() -> None:
    import quantide.migrations.manifests as manifests

    database = next(store for store in CONFIG_STORES if store.kind == "database")
    assert database.schema_version == BASELINE_VERSION == 1
    assert "DB_SCHEMA_VERSION" not in vars(manifests)


def test_sqlite_writer_rejects_source_target_and_lock_paths(tmp_path: Path) -> None:
    source_target = ROOT / ".should-not-create-quantide.db"
    with pytest.raises(BaselineError) as caught:
        create_v1_database(source_target)
    assert "源码树" in caught.value.detail
    assert not source_target.exists()

    target = tmp_path / "quantide.db"
    source_lock = ROOT / ".should-not-create-migration.lock"
    with pytest.raises(BaselineError) as caught_lock:
        create_v1_database(target, lock_path=source_lock)
    assert "源码树" in caught_lock.value.detail
    assert not target.exists()
    assert not source_lock.exists()


def test_sqlite_writer_rejects_a_symlink_alias_to_the_checkout(
    tmp_path: Path,
) -> None:
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(ROOT, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable for this Windows account")

    source_target = ROOT / ".should-not-create-alias-quantide.db"
    with pytest.raises(BaselineError) as caught:
        create_v1_database(alias / source_target.name)

    assert "源码树" in caught.value.detail
    assert not source_target.exists()


def test_independent_manifest_artifacts_get_distinct_profile_ids(
    tmp_path: Path,
) -> None:
    config_path = create_config_manifest(_config_dir(tmp_path) / "config_manifest.json")
    data_path = create_data_manifest(_data_dir(tmp_path) / "data_manifest.json")
    config_id = json.loads(config_path.read_text(encoding="utf-8"))["profile_id"]
    data_id = json.loads(data_path.read_text(encoding="utf-8"))["profile_id"]

    assert is_valid_profile_id(config_id)
    assert is_valid_profile_id(data_id)
    assert config_id != data_id


def test_explicit_matching_profile_id_is_written_to_both_manifests(
    tmp_path: Path,
) -> None:
    profile_id = new_profile_id()
    config_path = create_config_manifest(
        _config_dir(tmp_path) / "config_manifest.json", profile_id=profile_id
    )
    data_path = create_data_manifest(
        _data_dir(tmp_path) / "data_manifest.json", profile_id=profile_id
    )

    assert json.loads(config_path.read_text())["profile_id"] == profile_id
    assert json.loads(data_path.read_text())["profile_id"] == profile_id


@pytest.mark.parametrize("bad_id", ["", "profile-xyz", "profile-" + "A" * 32, 7])
def test_manifest_writer_refuses_an_invalid_profile_id(tmp_path: Path, bad_id: object) -> None:
    target = _config_dir(tmp_path) / "config_manifest.json"

    with pytest.raises(ManifestError) as caught:
        create_config_manifest(target, profile_id=bad_id)  # type: ignore[arg-type]

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert not target.exists()
