"""Real-file tests for the read-only restore preflight.

Each case builds a real paired v1 profile under pytest's temporary directory and
a real candidate bundle through the trusted writer. The preflight must derive
its plan only from the verified bundle, never create or modify any target, and
refuse every unsafe target before a future writer could start.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from quantide.config.paths import normalize_data_home
from quantide.core.instance_guard import acquire_instance_guard
from quantide.migrations.backup_bundle import create_profile_bundle
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.restore_drill import restore_candidate_bundle
from quantide.migrations.restore_preflight import (
    RestorePlanError,
    plan_rehearsal,
    plan_restore,
)

ORDER = ("fixture-p", "STOCK-7", 1, 125.0, "ord-89")
MODEL = b"\x80\x00\xff\r\n\x1a"
FACTOR = b"VALUE = 151\n"
STRATEGY = b'NAME = "restore-preflight"\n'


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _write_facts(config: Path, model: bytes = MODEL) -> None:
    (config / "models").mkdir()
    (config / "models" / "ref.bin").write_bytes(model)


def _separate_profile(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    root = (tmp_path / "source").resolve()
    config = root / "config"
    data = root / "data"
    factors = root / "factors-ext"
    strategies = root / "strategies-ext"
    for directory in (config, data, factors, strategies):
        directory.mkdir(mode=0o700, parents=True)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,app_home,factor_dir,strategy_dir) "
            "VALUES (1,?,?,?)",
            (str(data), str(factors), str(strategies)),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    _write_facts(config)
    (factors / "factor.py").write_bytes(FACTOR)
    (strategies / "strategy.py").write_bytes(STRATEGY)
    return config, data, factors, strategies


def _move_away(directories: tuple[Path, ...]) -> None:
    for directory in directories:
        os.rename(directory, directory.with_name(directory.name + "-gone"))


def _separate_bundle(tmp_path: Path) -> Path:
    config, data, factors, strategies = _separate_profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    _move_away((config, data, factors, strategies))
    return bundle


def _same_directory_profile(tmp_path: Path) -> Path:
    profile = (tmp_path / "source" / "profile").resolve()
    profile.mkdir(mode=0o700, parents=True)
    initialize_v1_profile(profile, app_version="0.6.0")
    with sqlite3.connect(profile / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,'','')"
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    (profile / "factors").mkdir()
    (profile / "factors" / "factor.py").write_bytes(FACTOR)
    _write_facts(profile)
    return profile


def _same_directory_bundle(tmp_path: Path) -> Path:
    profile = _same_directory_profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(profile, profile, bundle)
    _move_away((profile,))
    return bundle


def _shared_bundle(tmp_path: Path) -> Path:
    config, data, _factors, _strategies = _separate_profile(tmp_path)
    shared = (tmp_path / "shared-ext").resolve()
    shared.mkdir()
    (shared / "code.py").write_bytes(b"VALUE = 3\n")
    (config / "factors").mkdir()
    (config / "factors" / "local.py").write_bytes(b"FACTOR_LOCAL\n")
    (config / "strategies").mkdir()
    (config / "strategies" / "local.py").write_bytes(b"STRATEGY_LOCAL\n")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=?, strategy_dir=? WHERE id=1",
            (str(shared), str(shared)),
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    _move_away((config, data, shared))
    return bundle


def _error(call, *_args, **_kwargs) -> RestorePlanError:
    with pytest.raises(RestorePlanError) as caught:
        call(*_args, **_kwargs)
    return caught.value


# ---------------------------------------------------------------------------
# Positive plans: same-directory, separate and external relocation.
# ---------------------------------------------------------------------------


def test_same_directory_rehearsal_matches_drill_and_is_write_free(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox").resolve()
    bundle_before = _tree(bundle)

    plan = plan_rehearsal(bundle, sandbox)

    assert plan.profile_layout == "same_directory"
    assert plan.app_home == ""
    assert plan.config_home == sandbox / "profile"
    assert plan.data_home == plan.config_home
    assert [item.kind for item in plan.workspaces] == ["implicit", "implicit"]
    assert [item.target for item in plan.workspaces] == [
        plan.config_home / "factors",
        plan.config_home / "strategies",
    ]
    assert [item.stored_value for item in plan.workspaces] == ["", ""]
    summary = plan.summary()
    assert summary["scope"] == "profile_bundle_restore_preflight"
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["rehearsal_only"] is True
    assert summary["can_replace_live_profile"] is False
    assert summary["market_data"] == {"included": False, "policy": "untouched"}
    assert not sandbox.exists()
    assert _tree(bundle) == bundle_before

    restored = restore_candidate_bundle(bundle, sandbox)
    assert restored.config_home == plan.config_home
    assert restored.data_home == plan.data_home


def test_external_workspaces_are_relocated_to_the_explicit_root(tmp_path):
    bundle = _separate_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    config = base / "config"
    data = base / "data"
    workspace = base / "workspace"
    base.mkdir()
    config.mkdir()
    data.mkdir()
    workspace.mkdir()

    plan = plan_restore(
        bundle,
        config_home=config,
        data_home=data,
        workspace_root=workspace,
    )

    by_name = {item.name: item for item in plan.workspaces}
    assert by_name["factors"].kind == "external"
    assert by_name["factors"].target == workspace / "factors"
    assert by_name["factors"].stored_value == str(workspace / "factors")
    assert by_name["strategies"].target == workspace / "strategies"
    assert by_name["strategies"].stored_value == str(workspace / "strategies")
    assert plan.config_home == config
    assert plan.data_home == data
    assert plan.app_home == str(data)
    assert all(_tree(path) == {} for path in (config, data, workspace))


def test_shared_workspace_maps_both_settings_to_one_relocated_root(tmp_path):
    bundle = _shared_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    base.mkdir()
    workspace = base / "workspace"
    workspace.mkdir()

    plan = plan_restore(
        bundle,
        config_home=base / "config",
        data_home=base / "data",
        workspace_root=workspace,
    )

    by_name = {item.name: item for item in plan.workspaces}
    assert by_name["factors"].kind == "external"
    assert by_name["strategies"].kind == "shared"
    assert by_name["factors"].target == workspace / "factors"
    assert by_name["strategies"].target == workspace / "factors"
    assert by_name["strategies"].stored_value == str(workspace / "factors")


def test_same_directory_external_workspace_needs_a_disjoint_root(tmp_path):
    profile = _same_directory_profile(tmp_path)
    external = (tmp_path / "external").resolve()
    external.mkdir()
    (external / "factor.py").write_bytes(FACTOR)
    with sqlite3.connect(profile / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=? WHERE id=1", (str(external),)
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(profile, profile, bundle)
    _move_away((profile, external))

    base = (tmp_path / "target").resolve()
    base.mkdir()
    missing = _error(plan_restore, bundle, config_home=base / "profile")
    overlap = _error(
        plan_restore,
        bundle,
        config_home=base / "profile",
        workspace_root=base / "profile",
    )
    plan = plan_restore(
        bundle,
        config_home=base / "profile",
        workspace_root=base / "workspace",
    )

    assert missing.code == "workspace_root_required"
    assert overlap.code == "root_overlap"
    by_name = {item.name: item for item in plan.workspaces}
    assert by_name["factors"].target == base / "workspace" / "factors"


def test_existing_empty_target_directories_are_accepted_without_writes(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    config = (tmp_path / "target" / "config").resolve()
    config.mkdir(parents=True)
    before = _tree(config)

    plan = plan_restore(bundle, config_home=config)

    assert plan.config_home == config
    assert plan.data_home == config
    assert _tree(config) == before


# ---------------------------------------------------------------------------
# Bundle mismatch, corruption and version compatibility.
# ---------------------------------------------------------------------------


def test_corrupt_bundle_is_refused_before_target_creation(tmp_path):
    bundle = _separate_bundle(tmp_path)
    (bundle / "user_files" / "config" / "models" / "ref.bin").write_bytes(b"tampered")
    target = (tmp_path / "target").resolve()

    error = _error(plan_restore, bundle, config_home=target)

    assert error.code == "bundle_invalid"
    assert not target.exists()


@pytest.mark.parametrize("field", ["bundle_version", "versions"])
def test_incompatible_bundle_version_is_refused(tmp_path, field):
    bundle = _separate_bundle(tmp_path)
    manifest = bundle / "bundle_manifest.json"
    payload = manifest.read_text(encoding="utf-8")
    if field == "bundle_version":
        manifest.write_text(
            payload.replace('"bundle_version": 3', '"bundle_version": 99'),
            encoding="utf-8",
        )
    else:
        manifest.write_text(
            payload.replace('"db_schema": 1', '"db_schema": 2'), encoding="utf-8"
        )
    target = (tmp_path / "target").resolve()

    error = _error(plan_restore, bundle, config_home=target)

    assert error.code == "bundle_version"
    assert error.stage == "version"
    assert not target.exists()


def test_bundle_cannot_claim_to_be_restore_ready(tmp_path):
    bundle = _separate_bundle(tmp_path)
    manifest = bundle / "bundle_manifest.json"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            '"restore_ready": false', '"restore_ready": true'
        ),
        encoding="utf-8",
    )

    error = _error(
        plan_restore,
        bundle,
        config_home=(tmp_path / "target").resolve(),
    )

    assert error.code == "bundle_invalid"


# ---------------------------------------------------------------------------
# Explicit root and overlap contract.
# ---------------------------------------------------------------------------


def test_relative_and_parent_reference_roots_are_refused(tmp_path):
    bundle = _separate_bundle(tmp_path)

    relative = _error(plan_restore, bundle, config_home="relative/path")
    parent = _error(
        plan_restore,
        bundle,
        config_home=f"{tmp_path}/a/../b",
    )

    assert relative.code == "invalid_path"
    assert parent.code == "invalid_path"


def test_source_checkout_root_is_refused_with_a_real_bundle(tmp_path):
    bundle = _separate_bundle(tmp_path)
    repo = Path(__file__).resolve().parents[4]
    target = repo / "should-never-exist-restore-preflight"

    error = _error(plan_restore, bundle, config_home=target)

    assert error.code == "target_in_source"
    assert not target.exists()


def test_ancestor_symlink_is_refused_with_zero_writes(tmp_path):
    bundle = _separate_bundle(tmp_path)
    real = (tmp_path / "real").resolve()
    real.mkdir()
    alias = (tmp_path / "alias").resolve()
    alias.symlink_to(real, target_is_directory=True)

    error = _error(plan_restore, bundle, config_home=alias / "target")

    assert error.code == "target_unsafe"
    assert list(real.iterdir()) == []


def test_config_and_data_roots_must_not_overlap(tmp_path):
    bundle = _separate_bundle(tmp_path)
    config = (tmp_path / "target").resolve()
    config.mkdir()

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=config / "data",
    )

    assert error.code == "root_overlap"


def test_target_must_not_overlap_the_bundle(tmp_path):
    bundle = _separate_bundle(tmp_path)

    error = _error(plan_restore, bundle, config_home=bundle / "nested")

    assert error.code == "target_overlaps_bundle"


def test_target_must_not_overlap_default_market_data(tmp_path):
    bundle = _separate_bundle(tmp_path)
    market = (tmp_path / "market").resolve()
    (market / "data").mkdir(parents=True)
    sentinel = market / "data" / "daily.parquet"
    sentinel.write_bytes(b"market")
    before = _tree(market)

    error = _error(
        plan_restore,
        bundle,
        config_home=market / "profile",
        market_data_home=market,
    )

    assert error.code == "target_overlaps_market_data"
    assert _tree(market) == before


def test_external_workspace_root_must_be_explicit_and_disjoint(tmp_path):
    bundle = _separate_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    base.mkdir()

    missing = _error(
        plan_restore,
        bundle,
        config_home=base / "config",
        data_home=base / "data",
    )
    overlap = _error(
        plan_restore,
        bundle,
        config_home=base / "config",
        data_home=base / "data",
        workspace_root=base / "config",
    )

    assert missing.code == "workspace_root_required"
    assert overlap.code == "root_overlap"


def test_unused_workspace_root_is_refused(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    base = (tmp_path / "target").resolve()

    error = _error(
        plan_restore,
        bundle,
        config_home=base / "profile",
        workspace_root=base / "workspace",
    )

    assert error.code == "workspace_root_unused"


def test_separate_bundle_requires_an_explicit_data_root(tmp_path):
    bundle = _separate_bundle(tmp_path)

    error = _error(
        plan_restore,
        bundle,
        config_home=(tmp_path / "target" / "config").resolve(),
    )

    assert error.code == "layout_mismatch"


def test_same_directory_bundle_rejects_a_different_data_root(tmp_path):
    bundle = _same_directory_bundle(tmp_path)

    error = _error(
        plan_restore,
        bundle,
        config_home=(tmp_path / "target" / "config").resolve(),
        data_home=(tmp_path / "target" / "data").resolve(),
    )

    assert error.code == "layout_mismatch"


# ---------------------------------------------------------------------------
# Existing targets: stopped check, identity, secrets and unknown content.
# ---------------------------------------------------------------------------


def test_running_target_is_refused_before_any_write(tmp_path):
    bundle = _separate_bundle(tmp_path)
    target = (tmp_path / "target").resolve()
    config = target / "config"
    data = target / "data"
    config.mkdir(parents=True)
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    before = (_tree(config), _tree(data))
    guard = acquire_instance_guard(
        config / ".quantide.pid", "Millionaire", publish_pid=False
    )
    try:
        error = _error(
            plan_restore,
            bundle,
            config_home=config,
            data_home=data,
            workspace_root=(tmp_path / "workspace").resolve(),
        )
    finally:
        guard.release()

    assert error.code == "target_active"
    assert error.state.value == "LOCKED"
    assert (_tree(config), _tree(data)) == before


def test_unreadable_activity_is_refused(tmp_path):
    bundle = _separate_bundle(tmp_path)
    target = (tmp_path / "target").resolve()
    config = target / "config"
    data = target / "data"
    config.mkdir(parents=True)
    data.mkdir()
    (config / ".quantide.pid.lock").symlink_to(config / "missing")

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=data,
        workspace_root=(tmp_path / "workspace").resolve(),
    )

    assert error.code == "target_activity_unknown"


def test_existing_same_profile_target_is_not_reported_overwritable(tmp_path):
    bundle = _separate_bundle(tmp_path)
    sandbox = (tmp_path / "restored").resolve()
    restored = restore_candidate_bundle(bundle, sandbox)
    workspace = (tmp_path / "new-workspace").resolve()
    workspace.mkdir()
    before = (_tree(restored.config_home), _tree(restored.data_home))

    error = _error(
        plan_restore,
        bundle,
        config_home=restored.config_home,
        data_home=restored.data_home,
        workspace_root=workspace,
    )

    assert error.code == "target_profile_same"
    assert (_tree(restored.config_home), _tree(restored.data_home)) == before


def test_existing_different_profile_target_is_refused(tmp_path):
    bundle = _separate_bundle(tmp_path)
    target = (tmp_path / "target").resolve()
    config = target / "config"
    data = target / "data"
    config.mkdir(parents=True)
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    before = (_tree(config), _tree(data))
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=data,
        workspace_root=workspace,
    )

    assert error.code == "target_profile_different"
    assert (_tree(config), _tree(data)) == before


def test_secret_bearing_target_is_not_reported_overwritable(tmp_path):
    bundle = _separate_bundle(tmp_path)
    target = (tmp_path / "target").resolve()
    config = target / "config"
    config.mkdir(parents=True)
    secret = config / ".session-key"
    secret.write_bytes(b"foreign-secret")

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=target / "data",
        workspace_root=(tmp_path / "workspace").resolve(),
    )

    assert error.code == "target_secret_present"
    assert secret.read_bytes() == b"foreign-secret"


def test_unknown_target_content_is_not_reported_overwritable(tmp_path):
    bundle = _separate_bundle(tmp_path)
    target = (tmp_path / "target").resolve()
    config = target / "config"
    config.mkdir(parents=True)
    marker = config / "notes.txt"
    marker.write_bytes(b"keep")

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=target / "data",
        workspace_root=(tmp_path / "workspace").resolve(),
    )

    assert error.code == "target_unknown_content"
    assert marker.read_bytes() == b"keep"


def test_rehearsal_requires_a_brand_new_sandbox(tmp_path):
    bundle = _separate_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox").resolve()
    sandbox.mkdir()

    error = _error(plan_rehearsal, bundle, sandbox)

    assert error.code == "target_exists"


# ---------------------------------------------------------------------------
# Real market data stays untouched.
# ---------------------------------------------------------------------------


def test_successful_plan_leaves_market_data_byte_stable(tmp_path):
    bundle = _separate_bundle(tmp_path)
    market = (tmp_path / "market").resolve()
    (market / "data" / "bars" / "daily").mkdir(parents=True)
    sentinel = market / "data" / "bars" / "daily" / "000001.parquet"
    sentinel.write_bytes(b"market-bytes")
    before = _tree(market)

    plan = plan_restore(
        bundle,
        config_home=(tmp_path / "target" / "config").resolve(),
        data_home=(tmp_path / "target" / "data").resolve(),
        workspace_root=(tmp_path / "target" / "workspace").resolve(),
        market_data_home=market,
    )

    assert plan.summary()["market_data"] == {
        "included": False,
        "policy": "untouched",
    }
    assert _tree(market) == before


def test_plan_never_creates_any_target_root(tmp_path):
    bundle = _separate_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    bundle_before = _tree(bundle)

    plan_restore(
        bundle,
        config_home=base / "config",
        data_home=base / "data",
        workspace_root=base / "workspace",
    )

    assert not base.exists()
    assert _tree(bundle) == bundle_before


def test_plan_does_not_trust_a_tampered_caller_copy(tmp_path):
    bundle = _separate_bundle(tmp_path)
    copy = (tmp_path / "copy").resolve()
    shutil.copytree(bundle, copy)
    target = copy / "user_files" / "config" / "models" / "ref.bin"
    target.write_bytes(b"tampered")
    # A caller cannot repair confidence by editing the manifest hash.
    manifest = copy / "bundle_manifest.json"
    original = manifest.read_text(encoding="utf-8")
    digest = hashlib.sha256(b"tampered").hexdigest()
    manifest.write_text(
        original.replace(
            hashlib.sha256(MODEL).hexdigest(), digest
        ),
        encoding="utf-8",
    )

    error = _error(
        plan_restore,
        copy,
        config_home=(tmp_path / "target").resolve(),
    )

    assert error.code == "bundle_invalid"
    assert not (tmp_path / "target").exists()


def test_mismatched_paired_target_is_refused_as_unknown_content(tmp_path):
    bundle = _separate_bundle(tmp_path)
    left = (tmp_path / "left").resolve()
    right = (tmp_path / "right").resolve()
    for root in (left, right):
        root.mkdir(parents=True)
        initialize_v1_profile(root, app_version="0.6.0")
    config = left
    data = right
    before = (_tree(config), _tree(data))

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=data,
        workspace_root=(tmp_path / "workspace").resolve(),
    )

    assert error.code == "target_unknown_content"
    assert (_tree(config), _tree(data)) == before


def test_symlinked_target_entry_is_refused_as_unknown_content(tmp_path):
    bundle = _separate_bundle(tmp_path)
    target = (tmp_path / "target").resolve()
    config = target / "config"
    config.mkdir(parents=True)
    external = (tmp_path / "external.txt").resolve()
    external.write_bytes(b"outside")
    (config / "config_manifest.json").symlink_to(external)
    before = external.read_bytes()

    error = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=target / "data",
        workspace_root=(tmp_path / "workspace").resolve(),
    )

    assert error.code == "target_unknown_content"
    assert external.read_bytes() == before


def test_market_data_home_must_be_explicit_and_absolute(tmp_path):
    bundle = _separate_bundle(tmp_path)

    error = _error(
        plan_restore,
        bundle,
        config_home=(tmp_path / "target" / "config").resolve(),
        data_home=(tmp_path / "target" / "data").resolve(),
        workspace_root=(tmp_path / "target" / "workspace").resolve(),
        market_data_home="relative/market",
    )

    assert error.code == "market_data_invalid"


def test_existing_non_empty_workspace_root_is_refused(tmp_path):
    bundle = _separate_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    workspace = base / "workspace"
    (workspace / "factors").mkdir(parents=True)
    marker = workspace / "factors" / "old.py"
    marker.write_bytes(b"old")
    before = _tree(workspace)

    error = _error(
        plan_restore,
        bundle,
        config_home=base / "config",
        data_home=base / "data",
        workspace_root=workspace,
    )

    assert error.code == "target_unknown_content"
    assert _tree(workspace) == before


def test_default_market_data_home_is_guarded_without_an_explicit_argument(tmp_path):
    bundle = _separate_bundle(tmp_path)
    default_market = Path(normalize_data_home())
    target = default_market / "restore-preflight-profile"

    error = _error(
        plan_restore,
        bundle,
        config_home=target,
        data_home=target.with_name(target.name + "-data"),
        workspace_root=target.with_name(target.name + "-workspace"),
    )

    assert error.code == "target_overlaps_market_data"
    assert not target.exists()


def test_plan_records_the_guarded_default_market_home(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    plan = plan_restore(bundle, config_home=(tmp_path / "target" / "profile").resolve())

    assert plan.market_data_home == Path(normalize_data_home())
    assert plan.summary()["market_data"] == {
        "included": False,
        "policy": "untouched",
    }


def test_same_directory_plan_relocates_a_non_empty_app_home_to_the_profile(tmp_path):
    profile = (tmp_path / "source" / "profile").resolve()
    profile.mkdir(mode=0o700, parents=True)
    initialize_v1_profile(profile, app_version="0.6.0")
    with sqlite3.connect(profile / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,app_home,factor_dir,strategy_dir) "
            "VALUES (1,?, '', '')",
            (str(profile),),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(profile, profile, bundle)
    _move_away((profile,))

    plan = plan_restore(bundle, config_home=(tmp_path / "target" / "profile").resolve())

    assert plan.app_home == str(plan.config_home)
    assert plan.summary()["app_home_relocated"] is True


def test_rehearsal_plan_matches_the_drill_workspace_values(tmp_path):
    bundle = _separate_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox").resolve()

    plan = plan_rehearsal(bundle, sandbox)
    by_name = {item.name: item for item in plan.workspaces}
    assert by_name["factors"].target == sandbox / "factors"
    assert by_name["strategies"].target == sandbox / "strategies"

    restored = restore_candidate_bundle(bundle, sandbox)
    assert restored.config_home == plan.config_home
    assert restored.data_home == plan.data_home
    assert restored.factor_dir == by_name["factors"].stored_value
    assert restored.strategy_dir == by_name["strategies"].stored_value
    assert restored.app_home == plan.app_home


def test_ancestor_file_is_refused_as_not_a_directory(tmp_path):
    bundle = _separate_bundle(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"not-a-directory")

    error = _error(plan_restore, bundle, config_home=blocker / "config")

    assert error.code == "target_not_directory"
    assert blocker.read_bytes() == b"not-a-directory"


def test_symlinked_workspace_target_is_refused_before_any_write(tmp_path):
    bundle = _separate_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    workspace = base / "workspace"
    real = (tmp_path / "real-workspace").resolve()
    workspace.mkdir(parents=True)
    real.mkdir()
    (workspace / "factors").symlink_to(real, target_is_directory=True)

    error = _error(
        plan_restore,
        bundle,
        config_home=base / "config",
        data_home=base / "data",
        workspace_root=workspace,
    )

    assert error.code == "target_unsafe"
    assert list(real.iterdir()) == []


def test_rehearsal_requires_an_existing_parent_like_the_drill(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    nested = (tmp_path / "missing" / "parent" / "sandbox").resolve()

    error = _error(plan_rehearsal, bundle, nested)

    assert error.code == "target_parent_missing"
    assert not (tmp_path / "missing").exists()


def test_rehearsal_plan_targets_match_every_drill_target(tmp_path):
    bundle = _shared_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox").resolve()

    plan = plan_rehearsal(bundle, sandbox)
    restored = restore_candidate_bundle(bundle, sandbox)

    assert plan.config_home == restored.config_home
    assert plan.data_home == restored.data_home
    assert plan.app_home == restored.app_home
    by_name = {item.name: item for item in plan.workspaces}
    assert by_name["factors"].stored_value == restored.factor_dir
    assert by_name["strategies"].stored_value == restored.strategy_dir


def test_summary_contains_no_target_or_bundle_paths(tmp_path):
    bundle = _separate_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    plan = plan_restore(
        bundle,
        config_home=base / "config",
        data_home=base / "data",
        workspace_root=base / "workspace",
    )

    payload = json.dumps(plan.summary(), ensure_ascii=False)

    assert str(tmp_path) not in payload
    assert str(bundle) not in payload


def test_same_directory_rehearsal_relocates_external_workspaces_like_the_drill(tmp_path):
    profile = _same_directory_profile(tmp_path)
    external = (tmp_path / "external").resolve()
    external.mkdir()
    (external / "factor.py").write_bytes(FACTOR)
    with sqlite3.connect(profile / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=? WHERE id=1", (str(external),)
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(profile, profile, bundle)
    _move_away((profile, external))
    sandbox = (tmp_path / "sandbox").resolve()

    plan = plan_rehearsal(bundle, sandbox)
    by_name = {item.name: item for item in plan.workspaces}
    assert by_name["factors"].target == sandbox / "factors"
    assert by_name["factors"].stored_value == str(sandbox / "factors")

    restored = restore_candidate_bundle(bundle, sandbox)
    assert restored.config_home == plan.config_home == sandbox / "profile"
    assert restored.data_home == plan.data_home == sandbox / "profile"
    assert restored.factor_dir == by_name["factors"].stored_value
    assert restored.strategy_dir == by_name["strategies"].stored_value


def test_same_directory_explicit_data_root_must_pass_literal_checks(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    base = (tmp_path / "target").resolve()
    base.mkdir()
    config = base / "profile"

    terminal_link = (tmp_path / "profile-link").resolve()
    terminal_link.symlink_to(config)
    ancestor = (tmp_path / "ancestor").resolve()
    ancestor.symlink_to(base, target_is_directory=True)

    terminal = _error(
        plan_restore, bundle, config_home=config, data_home=terminal_link
    )
    through_ancestor = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=ancestor / "profile",
    )
    dotdot = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=f"{base}/a/../profile",
    )
    relative = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home="relative/profile",
    )
    relative_to_root = _error(
        plan_restore,
        bundle,
        config_home=config,
        data_home=os.path.relpath(config),
    )

    assert terminal.code == "target_unsafe"
    assert through_ancestor.code == "target_unsafe"
    assert dotdot.code == "invalid_path"
    assert relative.code == "invalid_path"
    assert relative_to_root.code == "invalid_path"
    assert not config.exists()


def test_same_directory_explicit_data_root_accepts_the_canonical_root(tmp_path):
    bundle = _same_directory_bundle(tmp_path)
    base = (tmp_path / "target").resolve()

    omitted = plan_restore(bundle, config_home=base / "profile")
    explicit = plan_restore(
        bundle,
        config_home=base / "profile",
        data_home=base / "profile",
    )

    assert omitted.data_home == omitted.config_home == base / "profile"
    assert explicit.data_home == explicit.config_home == base / "profile"
    assert not base.exists()
