"""AC-5111: data-layout refusal, preservation of raw market data, and cache roles."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from quantide.migrations import (
    PRODUCTION_REGISTRY,
    Migration,
    MigrationContext,
    apply_migrations,
    compute_checksum,
)

FIXTURE = Path(__file__).resolve().parents[3] / "assets" / "upgrade" / "v06_v1_baseline"


def _copy_fixture(tmp_path: Path) -> Path:
    target = tmp_path / "profile"
    shutil.copytree(FIXTURE, target)
    return target


def _snapshot(*roots: Path) -> dict[str, bytes]:
    state: dict[str, bytes] = {}
    for root in roots:
        for item in sorted(root.rglob("*")):
            rel = f"{root.name}/{item.relative_to(root)}"
            state[rel] = b"<dir>" if item.is_dir() else item.read_bytes()
    return state


def _apply_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    connection.execute("ALTER TABLE review_ledger RENAME COLUMN display_name TO label")
    connection.execute(
        "ALTER TABLE review_ledger ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1"
    )
    connection.execute(
        "UPDATE review_ledger SET status_code = CASE status "
        "WHEN 'new' THEN 0 WHEN 'filled' THEN 1 ELSE -1 END"
    )


def _verify_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    columns = {row[1] for row in connection.execute("PRAGMA table_info(review_ledger)")}
    assert {"label", "status_code"} <= columns


def test_startup_refuses_a_successor_data_layout_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quantide.app_factory import create_app
    from quantide.config.paths import set_app_config_dir_override
    from quantide.data.schema_guard import StorageState
    from quantide.migrations.startup import StartupStorageError

    profile = _copy_fixture(tmp_path)
    manifest = profile / "data_manifest.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    # Test-plan "config/data manifest 写入 v99" case: a clearly-newer layout.
    payload["data_layout_version"] = 99
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))

    before = _snapshot(profile)
    previous = set_app_config_dir_override(profile)
    try:
        with pytest.raises(StartupStorageError) as caught:
            create_app(app_config_dir=profile, enforce_single_instance=False)
    finally:
        set_app_config_dir_override(previous)

    assert caught.value.state is StorageState.DATA_LAYOUT_NEWER
    assert _snapshot(profile) == before


def test_non_additive_upgrade_preserves_raw_market_data_and_ignores_cache(
    tmp_path: Path,
) -> None:
    profile = _copy_fixture(tmp_path)
    # Seed real invalidatable caches (manifest rebuildable=True) to prove the
    # migration never treats them as facts.
    (profile / "samples" / "v1").mkdir(parents=True, exist_ok=True)
    (profile / "samples" / "v1" / "sample.parquet").write_bytes(b"SAMPLE-CACHE")
    (profile / "market-snapshots").mkdir(parents=True, exist_ok=True)
    (profile / "market-snapshots" / "2024-01-02.json").write_text("{}", encoding="utf-8")

    raw_before = {
        p.relative_to(profile).as_posix(): p.read_bytes()
        for p in (profile / "data").rglob("*")
        if p.is_file()
    }
    cache_before = {
        p.relative_to(profile).as_posix(): p.read_bytes()
        for name in ("samples", "market-snapshots")
        for p in (profile / name).rglob("*")
        if p.is_file()
    }
    assert "data/calendar.parquet" in raw_before
    assert any(k.startswith("data/bars/daily/") for k in raw_before)

    registry = PRODUCTION_REGISTRY.with_migration(
        Migration(
            2,
            "v2_test_preserve_raw",
            compute_checksum("ac5111-test-only-preserve-raw"),
            _apply_v2,
            _verify_v2,
        )
    )
    apply_migrations(
        profile / "quantide.db",
        registry=registry,
        lock_path=profile / "migrate.lock",
        app_version="0.6.0",
    )
    with sqlite3.connect(profile / "quantide.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert connection.execute("SELECT label FROM review_ledger ORDER BY id").fetchall() == [
            ("Alice",),
            ("Bob",),
            ("Carol",),
        ]

    raw_after = {
        p.relative_to(profile).as_posix(): p.read_bytes()
        for p in (profile / "data").rglob("*")
        if p.is_file()
    }
    cache_after = {
        p.relative_to(profile).as_posix(): p.read_bytes()
        for name in ("samples", "market-snapshots")
        for p in (profile / name).rglob("*")
        if p.is_file()
    }
    assert raw_after == raw_before
    assert cache_after == cache_before


def test_manifest_rejects_cache_marked_as_fact_and_fact_marked_as_cache() -> None:
    """MUT-5109: misclassifying a cache as a fact (or vice versa) is refused.

    The classification is load-bearing: the strict v1 payload validator must not
    accept a fact store flagged rebuildable, nor a cache store flagged durable.
    """
    from quantide.data.schema_guard import StorageState
    from quantide.migrations.manifests import inspect_config_payload

    base = json.loads((FIXTURE / "config_manifest.json").read_text(encoding="utf-8"))
    assert inspect_config_payload(base).state is StorageState.CURRENT

    def _mutated(kind: str, rebuildable: bool) -> dict:
        payload = json.loads(json.dumps(base))
        for store in payload["stores"]:
            if store["kind"] == kind:
                store["rebuildable"] = rebuildable
        return payload

    # Fact marked rebuildable (would be dropped as a disposable cache).
    assert (
        inspect_config_payload(_mutated("database", True)).state
        is StorageState.VERSION_TABLE_INCONSISTENT
    )
    # Cache marked durable (would be migrated as a fact).
    assert (
        inspect_config_payload(_mutated("installed_samples", False)).state
        is StorageState.VERSION_TABLE_INCONSISTENT
    )
