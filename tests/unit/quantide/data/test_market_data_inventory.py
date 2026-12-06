"""Read-only market-data inventory plan for the explicit ``include-data`` slice.

Every fixture is a real paired v1 profile under pytest's temporary directory.
The plan must never write to, delete from or checkpoint the source, and must not
read secret or local-registration files. Fail-closed cases (symlinks, special
files, overlaps, unknown content, damaged profiles) are exercised with real
filesystem objects.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.migrations.backup_inventory import (
    CATEGORY_EXCLUDED,
    CATEGORY_UNRESOLVED,
    REASON_LOCAL_TARGET_REGISTRY,
    REASON_MARKET_DATA,
    REASON_SECRET,
    REASON_SYMLINK,
    REASON_UNREADABLE,
    REASON_UNRECOGNIZED,
    InventoryError,
    plan_profile_inventory,
)
from quantide.migrations.market_data_inventory import (
    REASON_OVERLAPS_PROFILE_ASSET,
    STORE_DUPLICATE,
    STORE_MISSING,
    STORE_PRESENT,
    STORE_UNRESOLVED,
)

REPO_ROOT = Path(__file__).resolve().parents[4]

FIFO_SCRIPT = (
    "import json, sys\n"
    "from quantide.migrations.backup_inventory import plan_profile_inventory\n"
    "plan = plan_profile_inventory(sys.argv[1], sys.argv[2], include_data=True)\n"
    "print(json.dumps(plan.summary()))\n"
)


def _profile(tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config-home"
    data = tmp_path / "data-home"
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute("INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')")
    return config, data


def _same_directory_profile(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "same"
    config.mkdir()
    initialize_v1_profile(config, app_version="0.6.0")
    return config


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _write(path: Path, payload: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return path


def _states(plan) -> dict[str, str]:
    return {store.path: store.state for store in plan.market_stores}


def _exclusions(plan, role: str):
    return [item for item in plan.exclusions if item.role == role]


def _item(plan, role: str):
    matches = [item for item in plan.items if item.role == role]
    assert len(matches) == 1, [item.role for item in plan.items]
    return matches[0]


def test_default_plan_still_excludes_market_data(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily" / "000001.parquet", "bars")

    plan = plan_profile_inventory(config, data)

    assert plan.market_stores == ()
    assert plan.include_data is False
    market = _exclusions(plan, "market_data")
    assert len(market) == 1
    assert market[0].reason == REASON_MARKET_DATA
    assert market[0].category == CATEGORY_EXCLUDED
    assert plan.summary()["market_data"] == {
        "included": False,
        "reason": REASON_MARKET_DATA,
    }
    assert plan.summary()["complete_backup"] is False
    assert plan.summary()["restore_ready"] is False
    assert "include_data" not in plan.summary()
    assert not any("bars" in item.relative_path for item in plan.items)


def test_separate_root_include_data_lists_declared_stores(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily" / "2024" / "000001.parquet", "daily")
    _write(data / "data" / "bars" / "daily" / "2024" / "000002.parquet", "daily2")
    _write(data / "data" / "calendar.parquet", "calendar")
    _write(data / "data" / "index_weight.parquet", "weights")
    _write(data / "data" / "aux" / "st_status" / "2024.parquet", "st")
    before = (_tree(config), _tree(data))

    plan = plan_profile_inventory(config, data, include_data=True)
    again = plan_profile_inventory(config, data, include_data=True)

    assert (_tree(config), _tree(data)) == before
    assert plan.items == again.items
    assert plan.exclusions == again.exclusions

    daily = _item(plan, "daily_bars")
    assert daily.relative_path == "data/bars/daily"
    assert daily.kind == "tree"
    assert daily.empty_directories == 0
    assert {file.path for file in daily.files} == {
        "data/bars/daily/2024/000001.parquet",
        "data/bars/daily/2024/000002.parquet",
    }
    calendar = _item(plan, "calendar")
    assert calendar.kind == "file"
    assert calendar.files[0].sha256
    assert _item(plan, "index_weight_file").relative_path == "data/index_weight.parquet"
    assert _item(plan, "aux_st_status").relative_path == "data/aux/st_status"

    states = _states(plan)
    assert states["data/bars/daily"] == STORE_PRESENT
    assert states["data/calendar.parquet"] == STORE_PRESENT
    assert states["data/index_weight.parquet"] == STORE_PRESENT
    assert states["data/aux/st_status"] == STORE_PRESENT
    assert states["data/bars/minute30"] == STORE_MISSING
    assert states["data/limit_price"] == STORE_MISSING

    summary = plan.summary()
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["scope"] == "profile_inventory"
    market = summary["market_data"]
    assert market["included"] is True
    assert market["layout"] == "data_home/data"
    assert {entry["path"] for entry in market["stores"]} == {
        store.path for store in plan.market_stores
    }
    assert all(
        entry["state"] == STORE_MISSING
        for entry in market["stores"]
        if entry["path"] == "data/bars/minute30"
    )


def test_empty_market_data_is_planned_as_missing_without_error(tmp_path):
    config, data = _profile(tmp_path)
    (data / "data").mkdir()

    plan = plan_profile_inventory(config, data, include_data=True)

    assert plan.items
    assert all(store.state == STORE_MISSING for store in plan.market_stores)
    assert plan.coverage_complete is True
    assert not any(item.relative_path.startswith("data/") for item in plan.items)


def test_absent_market_root_is_missing_not_unresolved(tmp_path):
    config, data = _profile(tmp_path)

    plan = plan_profile_inventory(config, data, include_data=True)

    assert all(store.state == STORE_MISSING for store in plan.market_stores)
    assert plan.coverage_complete is True
    assert not _exclusions(plan, "market_data")


def test_same_directory_profile_does_not_double_count_core_or_user_assets(tmp_path):
    config = _same_directory_profile(tmp_path)
    _write(config / "data" / "bars" / "daily" / "000001.parquet", "bars")
    _write(config / "factors" / "demo.py", "VALUE = 1\n")
    _write(config / "strategies" / "demo.py", "VALUE = 2\n")
    before = _tree(config)

    plan = plan_profile_inventory(config, config, include_data=True)

    assert _tree(config) == before
    roles = [item.role for item in plan.items]
    assert roles.count("database") == 1
    assert roles.count("config_manifest") == 1
    assert roles.count("data_manifest") == 1
    assert roles.count("user_factors") == 1
    assert roles.count("user_strategies") == 1
    assert "config/factors" in plan.market_deduplicated
    assert "config/strategies" in plan.market_deduplicated
    assert "data_manifest.json" in plan.market_deduplicated
    assert _states(plan)["data/bars/daily"] == STORE_PRESENT


def test_market_symlink_is_unresolved_not_followed(tmp_path):
    config, data = _profile(tmp_path)
    outside = tmp_path / "outside-daily"
    _write(outside / "000001.parquet", "outside")
    (data / "data" / "bars").mkdir(parents=True)
    (data / "data" / "bars" / "daily").symlink_to(outside, target_is_directory=True)

    plan = plan_profile_inventory(config, data, include_data=True)

    exclusion = _exclusions(plan, "daily_bars")
    assert len(exclusion) == 1
    assert exclusion[0].reason == REASON_SYMLINK
    assert exclusion[0].category == CATEGORY_UNRESOLVED
    assert _states(plan)["data/bars/daily"] == STORE_UNRESOLVED
    assert plan.coverage_complete is False
    assert not any("000001.parquet" in file.path for item in plan.items for file in item.files)


def test_market_root_symlink_marks_every_store_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    outside = tmp_path / "outside-data"
    _write(outside / "calendar.parquet", "calendar")
    (data / "data").symlink_to(outside, target_is_directory=True)

    plan = plan_profile_inventory(config, data, include_data=True)

    market = _exclusions(plan, "market_data")
    assert len(market) == 1
    assert market[0].reason == REASON_SYMLINK
    assert market[0].category == CATEGORY_UNRESOLVED
    assert all(store.state == STORE_UNRESOLVED for store in plan.market_stores)
    assert not any(item.relative_path.startswith("data/") for item in plan.items)


def test_file_store_with_wrong_type_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    (data / "data").mkdir()
    (data / "data" / "calendar.parquet").mkdir()

    plan = plan_profile_inventory(config, data, include_data=True)

    exclusion = _exclusions(plan, "calendar")
    assert len(exclusion) == 1
    assert exclusion[0].category == CATEGORY_UNRESOLVED
    assert _states(plan)["data/calendar.parquet"] == STORE_UNRESOLVED


def test_directory_store_with_file_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily", "not-a-directory")

    plan = plan_profile_inventory(config, data, include_data=True)

    exclusion = _exclusions(plan, "daily_bars")
    assert len(exclusion) == 1
    assert exclusion[0].category == CATEGORY_UNRESOLVED
    assert _states(plan)["data/bars/daily"] == STORE_UNRESOLVED


def test_unknown_market_content_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "mystery.parquet", "?")
    _write(data / "data" / "bars" / "weekly" / "x.parquet", "?")

    plan = plan_profile_inventory(config, data, include_data=True)

    unknown = _exclusions(plan, "market_data_unknown")
    paths = {item.relative_path for item in unknown}
    assert paths == {"data/mystery.parquet", "data/bars/weekly"}
    assert all(item.category == CATEGORY_UNRESOLVED for item in unknown)
    assert plan.coverage_complete is False


def test_sidecar_in_market_tree_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily" / "000001.parquet", "bars")
    _write(data / "data" / "bars" / "daily" / "000001.parquet-wal", "wal")

    plan = plan_profile_inventory(config, data, include_data=True)

    exclusion = next(
        item for item in plan.exclusions if item.relative_path.endswith("000001.parquet-wal")
    )
    assert exclusion.category == CATEGORY_UNRESOLVED
    daily = _item(plan, "daily_bars")
    assert [file.path for file in daily.files] == ["data/bars/daily/000001.parquet"]


def test_secret_and_registration_are_excluded_without_reading(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily" / ".session-key", "TOP-SECRET")
    _write(data / "data" / "bars" / "daily" / "skill-targets.json", '{"target":"/x"}')
    before = _tree(data)

    plan = plan_profile_inventory(config, data, include_data=True)

    assert _tree(data) == before
    secret = next(item for item in plan.exclusions if item.relative_path.endswith(".session-key"))
    assert secret.reason == REASON_SECRET
    assert secret.category == CATEGORY_EXCLUDED
    registration = next(
        item for item in plan.exclusions if item.relative_path.endswith("skill-targets.json")
    )
    assert registration.reason == REASON_LOCAL_TARGET_REGISTRY
    assert registration.category == CATEGORY_EXCLUDED
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert "TOP-SECRET" not in encoded
    assert "/x" not in encoded


def test_known_market_lock_is_excluded(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily.lock", "")

    plan = plan_profile_inventory(config, data, include_data=True)

    lock = next(item for item in plan.exclusions if item.relative_path == "data/bars/daily.lock")
    assert lock.category == CATEGORY_EXCLUDED
    assert lock.reason == "lock"


def test_market_store_overlapping_a_profile_asset_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    daily = data / "data" / "bars" / "daily"
    _write(daily / "000001.parquet", "bars")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute("UPDATE app_state SET factor_dir = ? WHERE id = 1", (str(daily),))

    plan = plan_profile_inventory(config, data, include_data=True)

    exclusion = _exclusions(plan, "daily_bars")
    assert len(exclusion) == 1
    assert exclusion[0].category == CATEGORY_UNRESOLVED
    assert exclusion[0].reason == REASON_OVERLAPS_PROFILE_ASSET
    assert plan.coverage_complete is False


def test_separate_data_home_unknown_root_content_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "stray.parquet", "?")
    _write(data / "data" / "calendar.parquet", "calendar")

    plan = plan_profile_inventory(config, data, include_data=True)

    stray = next(item for item in plan.exclusions if item.relative_path == "stray.parquet")
    assert stray.category == CATEGORY_UNRESOLVED
    assert stray.reason == REASON_UNRECOGNIZED
    assert _states(plan)["data/calendar.parquet"] == STORE_PRESENT


def test_duplicate_market_store_is_reported_when_already_claimed(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily" / "000001.parquet", "bars")
    _write(data / "data" / "calendar.parquet", "calendar")
    from quantide.migrations.market_data_inventory import scan_market_data
    from quantide.migrations.profile_backup import _prepare_source

    source = _prepare_source(config, data, "manual")
    exclusions: list[tuple] = []
    result = scan_market_data(
        source,
        {"factor_dir": "", "strategy_dir": ""},
        claim=lambda *_args: False,
        exclude=lambda *args: exclusions.append(args),
    )

    states = {store.path: store.state for store in result.stores}
    assert states["data/bars/daily"] == STORE_DUPLICATE
    assert states["data/calendar.parquet"] == STORE_DUPLICATE
    assert not any(item.relative_path.startswith("data/") for item in result.items)


def test_damaged_profile_is_refused_before_market_scan(tmp_path):
    config, data = _profile(tmp_path)
    (data / "data_manifest.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(InventoryError):
        plan_profile_inventory(config, data, include_data=True)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
@pytest.mark.timeout(30)
def test_market_fifo_is_unresolved_without_blocking(tmp_path):
    config, data = _profile(tmp_path)
    daily = data / "data" / "bars" / "daily"
    _write(daily / "000001.parquet", "bars")
    os.mkfifo(daily / "pipe")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if part
    )

    completed = subprocess.run(
        [sys.executable, "-c", FIFO_SCRIPT, str(config), str(data)],
        capture_output=True,
        text=True,
        timeout=5.0,
        cwd=str(REPO_ROOT),
        env=env,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    summary = json.loads(completed.stdout.strip().splitlines()[-1])
    daily_item = next(item for item in summary["items"] if item["role"] == "daily_bars")
    assert daily_item["files"] == 1
    assert summary["coverage_complete"] is False
    assert any(
        item["role"] == "daily_bars"
        and item["category"] == CATEGORY_UNRESOLVED
        and item["reason"] == "not_a_regular_file"
        for item in summary["excluded"]
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not enforced on Windows")
def test_unreadable_market_store_is_unresolved_not_raised(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores POSIX permission bits")
    config, data = _profile(tmp_path)
    daily = data / "data" / "bars" / "daily"
    _write(daily / "000001.parquet", "bars")
    daily.chmod(0o000)
    try:
        plan = plan_profile_inventory(config, data, include_data=True)
    finally:
        daily.chmod(0o700)

    exclusion = next(item for item in plan.exclusions if item.role == "daily_bars")
    assert exclusion.reason == REASON_UNREADABLE
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_market_summary_never_leaks_absolute_paths_or_bytes(tmp_path):
    config, data = _profile(tmp_path)
    _write(data / "data" / "bars" / "daily" / "000001.parquet", "SECRET-BARS")

    plan = plan_profile_inventory(config, data, include_data=True)

    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert str(tmp_path) not in encoded
    assert "SECRET-BARS" not in encoded
    assert "sha256" not in encoded
    assert "bytes" in encoded
