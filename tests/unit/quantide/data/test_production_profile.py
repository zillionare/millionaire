"""Unified read-only production profile checks must not trust version markers."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from quantide.data.schema_guard import (
    StorageState,
    inspect_config_manifest,
    inspect_data_manifest,
    inspect_storage,
)
from quantide.migrations import (
    PRODUCTION_REGISTRY,
    ProfileError,
    create_config_manifest,
    create_data_manifest,
    create_v1_database,
    inspect_production_profile,
    require_current_profile,
)
from quantide.migrations.manifests import build_data_manifest, new_profile_id


def _profile(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data-home"
    config_dir.mkdir(parents=True)
    data_dir.mkdir()
    db_path = config_dir / "quantide.db"
    create_v1_database(db_path, app_version="0.6.0")
    profile_id = new_profile_id()
    config_path = create_config_manifest(config_dir / "config_manifest.json", profile_id=profile_id)
    data_path = create_data_manifest(data_dir / "data_manifest.json", profile_id=profile_id)
    return db_path, config_path, data_path, config_dir, data_dir


def _inspect(
    profile: tuple[Path, Path, Path, Path, Path],
):
    db_path, config_path, data_path, config_dir, data_dir = profile
    return inspect_production_profile(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        config_dir=config_dir,
        data_home=data_dir,
    )


def _probe(profile: tuple[Path, Path, Path, Path, Path]):
    db_path, config_path, data_path, config_dir, data_dir = profile
    return inspect_storage(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        config_dir=config_dir,
        data_home=data_dir,
        expected_checksums=PRODUCTION_REGISTRY.expected_checksums(),
        supported_db_version=1,
    )


def _rewrite_json(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _profile_bytes(profile: tuple[Path, Path, Path, Path, Path]) -> dict[str, bytes]:
    db_path, config_path, data_path, _, _ = profile
    return {
        "db": db_path.read_bytes(),
        "config": config_path.read_bytes(),
        "data": data_path.read_bytes(),
    }


def test_complete_profile_is_current_without_writing_anything(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    before = _profile_bytes(profile)
    before_files = sorted(item.name for item in tmp_path.rglob("*"))

    result = _inspect(profile)

    assert result.state is StorageState.CURRENT
    assert result.checksums_verified is True
    assert _profile_bytes(profile) == before
    assert sorted(item.name for item in tmp_path.rglob("*")) == before_files
    assert not list(tmp_path.rglob("*-wal"))
    assert not list(tmp_path.rglob("*-shm"))
    assert not list(tmp_path.rglob("*-journal"))


def test_version_probe_alone_does_not_validate_the_business_schema(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    db_path = profile[0]
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("DROP TABLE orders")
        connection.commit()
    finally:
        connection.close()
    before = db_path.read_bytes()

    assert _probe(profile).state is StorageState.CURRENT
    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "orders" in result.detail
    assert db_path.read_bytes() == before


def test_dropped_business_table_is_not_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    db_path = profile[0]
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("DROP TABLE positions")
        connection.commit()
    finally:
        connection.close()
    before = db_path.read_bytes()

    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "positions" in result.detail
    assert db_path.read_bytes() == before


def test_weakened_unique_index_is_not_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    db_path = profile[0]
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(
            "DROP INDEX idx_assets_portfolio_id_dt;"
            "CREATE UNIQUE INDEX idx_assets_portfolio_id_dt "
            "ON assets(portfolio_id, dt) WHERE portfolio_id IS NULL;"
        )
        connection.commit()
    finally:
        connection.close()
    before = db_path.read_bytes()

    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "idx_assets_portfolio_id_dt" in result.detail
    assert db_path.read_bytes() == before


def test_weakened_foreign_key_is_not_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    db_path = profile[0]
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(
            "CREATE TABLE trades_new ("
            "portfolio_id TEXT, tid TEXT PRIMARY KEY, "
            "qtoid TEXT REFERENCES orders(qtoid) ON DELETE CASCADE, "
            "foid TEXT, asset TEXT, shares FLOAT, price FLOAT, amount FLOAT, "
            "tm TEXT, side INTEGER, cid TEXT, fee FLOAT);"
            "INSERT INTO trades_new SELECT * FROM trades;"
            "DROP TABLE trades;"
            "ALTER TABLE trades_new RENAME TO trades;"
            "CREATE INDEX idx_trades_qtoid ON trades(qtoid);"
            "CREATE UNIQUE INDEX idx_trades_tid_tm ON trades(tid, tm);"
        )
        connection.commit()
    finally:
        connection.close()
    before = db_path.read_bytes()

    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "外键" in result.detail
    assert db_path.read_bytes() == before


def test_wrong_fact_cache_classification_is_not_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    config_path, data_path = profile[1], profile[2]
    payload = _read_json(data_path)
    stores = payload["stores"]
    assert isinstance(stores, list)
    for store in stores:
        if store["kind"] == "daily_bars":
            store["rebuildable"] = True
    _rewrite_json(data_path, payload)
    before = _profile_bytes(profile)

    assert _probe(profile).state is StorageState.CURRENT
    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "daily_bars" in result.detail
    assert _profile_bytes(profile) == before
    assert _read_json(data_path)["data_layout_version"] == 1
    assert _read_json(config_path)["config_version"] == 1


@pytest.mark.parametrize("missing", ["database", "config", "data"])
def test_half_built_profile_is_not_current(tmp_path: Path, missing: str) -> None:
    db_path, config_path, data_path, config_dir, data_dir = _profile(tmp_path)
    if missing == "database":
        db_path.unlink()
    elif missing == "config":
        config_path.unlink()
    else:
        data_path.unlink()

    result = inspect_production_profile(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        config_dir=config_dir,
        data_home=data_dir,
    )

    assert result.state is not StorageState.CURRENT


def test_unknown_top_level_fields_are_preserved_and_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    config_path, data_path = profile[1], profile[2]
    for path in (config_path, data_path):
        payload = _read_json(path)
        payload["future_field"] = {"kept": True}
        _rewrite_json(path, payload)
    before = _profile_bytes(profile)

    result = _inspect(profile)

    assert result.state is StorageState.CURRENT
    assert "未识别的顶层字段" in result.detail
    assert "future_field" not in result.detail
    assert _profile_bytes(profile) == before
    assert _read_json(config_path)["future_field"] == {"kept": True}
    assert _read_json(data_path)["future_field"] == {"kept": True}


def test_missing_required_contract_fields_are_not_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    config_path, data_path = profile[1], profile[2]

    config_payload = _read_json(config_path)
    del config_payload["last_migration"]
    _rewrite_json(config_path, config_payload)
    assert _inspect(profile).state is StorageState.VERSION_TABLE_INCONSISTENT

    config_payload["last_migration"] = {
        "name": "v1_baseline",
        "checksum": "sha256:" + "1" * 64,
        "applied_at": "2026-12-03T10:00:00+08:00",
    }
    _rewrite_json(config_path, config_payload)
    data_payload = _read_json(data_path)
    del data_payload["stores"]
    _rewrite_json(data_path, data_payload)

    assert _inspect(profile).state is StorageState.VERSION_TABLE_INCONSISTENT


def test_unknown_store_declaration_is_not_current(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    data_path = profile[2]
    config_payload = _read_json(profile[1])
    data_payload = build_data_manifest(
        app_version="0.6.0",
        updated_at="2026-12-03T10:00:00+08:00",
        profile_id=config_payload["profile_id"],
    )
    stores = data_payload["stores"]
    assert isinstance(stores, list)
    stores.append(
        {
            "kind": "ignored_fact",
            "path": "data/ignored",
            "schema_version": 1,
            "rebuildable": True,
        }
    )
    _rewrite_json(data_path, data_payload)
    before = data_path.read_bytes()

    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "ignored_fact" in result.detail
    assert data_path.read_bytes() == before


def test_profile_diagnostics_do_not_echo_secret_values(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    data_path = profile[2]
    payload = _read_json(data_path)
    payload["api_key"] = "super-secret-value"
    stores = payload["stores"]
    assert isinstance(stores, list)
    for store in stores:
        if store["kind"] == "daily_bars":
            store["rebuildable"] = True
    _rewrite_json(data_path, payload)

    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "super-secret-value" not in result.detail
    assert "api_key" not in result.detail
    assert "super-secret-value" not in json.dumps(
        {"detail": result.detail, "config": result.config.detail, "data": result.data.detail}
    )


def test_reads_the_database_and_each_manifest_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import quantide.data.schema_guard as schema_guard

    profile = _profile(tmp_path)
    reads: dict[str, int] = {}
    opens = {"count": 0}
    original_read_text = Path.read_text
    original_connect = schema_guard.sqlite3.connect

    def counting_read_text(self: Path, *args, **kwargs):
        reads[self.name] = reads.get(self.name, 0) + 1
        return original_read_text(self, *args, **kwargs)

    def counting_connect(*args, **kwargs):
        opens["count"] += 1
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    monkeypatch.setattr(schema_guard.sqlite3, "connect", counting_connect)

    assert _inspect(profile).state is StorageState.CURRENT
    assert reads["config_manifest.json"] == 1
    assert reads["data_manifest.json"] == 1
    assert opens["count"] == 1


def test_require_current_profile_raises_on_a_damaged_probe(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    db_path = profile[0]
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("DROP TABLE orders")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ProfileError) as caught:
        require_current_profile(
            db_path,
            config_manifest_path=profile[1],
            data_manifest_path=profile[2],
            config_dir=profile[3],
            data_home=profile[4],
        )

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "orders" in caught.value.detail


def test_cross_paired_config_and_data_manifests_are_not_current(
    tmp_path: Path,
) -> None:
    first = _profile(tmp_path / "first")
    second = _profile(tmp_path / "second")
    first_before = _profile_bytes(first)
    second_before = _profile_bytes(second)

    crossed = (
        first[0],
        first[1],
        second[2],
        first[3],
        second[4],
    )
    result = _inspect(crossed)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "profile 标识" in result.detail
    assert _profile_bytes(first) == first_before
    assert _profile_bytes(second) == second_before


@pytest.mark.parametrize("mutation", ["missing", "invalid", "mismatched"])
def test_unpaired_profile_ids_are_not_current(tmp_path: Path, mutation: str) -> None:
    profile = _profile(tmp_path)
    config_path, data_path = profile[1], profile[2]
    config_id = _read_json(config_path)["profile_id"]
    data_payload = _read_json(data_path)
    original_id = data_payload["profile_id"]
    if mutation == "missing":
        del data_payload["profile_id"]
        secret = config_id
    elif mutation == "invalid":
        data_payload["profile_id"] = "not-a-profile-id"
        secret = "not-a-profile-id"
    else:
        data_payload["profile_id"] = new_profile_id()
        secret = data_payload["profile_id"]
        assert secret != original_id
    _rewrite_json(data_path, data_payload)
    before = _profile_bytes(profile)

    result = _inspect(profile)

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "profile 标识" in result.detail
    assert secret not in result.detail
    assert original_id not in result.detail
    assert _profile_bytes(profile) == before


def test_matched_profile_files_still_inspect_after_moving_to_a_new_path(
    tmp_path: Path,
) -> None:
    original = _profile(tmp_path / "original")
    moved_config = tmp_path / "moved" / "config"
    moved_data = tmp_path / "moved" / "data"
    moved_config.mkdir(parents=True)
    moved_data.mkdir(parents=True)
    moved_db = moved_config / "quantide.db"
    moved_db.write_bytes(original[0].read_bytes())
    moved_config_manifest = moved_config / "config_manifest.json"
    moved_config_manifest.write_bytes(original[1].read_bytes())
    moved_data_manifest = moved_data / "data_manifest.json"
    moved_data_manifest.write_bytes(original[2].read_bytes())

    result = inspect_production_profile(
        moved_db,
        config_manifest_path=moved_config_manifest,
        data_manifest_path=moved_data_manifest,
        config_dir=moved_config,
        data_home=moved_data,
    )

    assert result.state is StorageState.CURRENT
    assert result.checksums_verified is True


def test_independent_single_manifest_artifacts_cannot_satisfy_the_full_entry(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data-home"
    config_dir.mkdir(parents=True)
    data_dir.mkdir()
    db_path = config_dir / "quantide.db"
    create_v1_database(db_path, app_version="0.6.0")
    # Independent artifacts each receive their own id; single-manifest checks
    # accept them, but the full entry must not treat them as one profile.
    config_path = create_config_manifest(config_dir / "config_manifest.json")
    data_path = create_data_manifest(data_dir / "data_manifest.json")
    assert inspect_config_manifest(config_path).state is StorageState.CURRENT
    assert inspect_data_manifest(data_path).state is StorageState.CURRENT
    before = {
        "db": db_path.read_bytes(),
        "config": config_path.read_bytes(),
        "data": data_path.read_bytes(),
    }

    result = inspect_production_profile(
        db_path,
        config_manifest_path=config_path,
        data_manifest_path=data_path,
        config_dir=config_dir,
        data_home=data_dir,
    )

    assert result.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert "profile 标识" in result.detail
    assert result.detail.count("profile-") == 0
    assert {
        "db": db_path.read_bytes(),
        "config": config_path.read_bytes(),
        "data": data_path.read_bytes(),
    } == before
