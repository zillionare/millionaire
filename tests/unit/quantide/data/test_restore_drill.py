"""Real-file tests for the internal candidate-bundle restore rehearsal.

Each fixture is a real paired v1 profile under pytest's temporary directory.
The candidate bundle is built through the trusted writer, every original source
is moved away, and the rehearsal restores only from the package into a new
sandbox. The strict production inspector must report ``CURRENT`` for the actual
restored target, and the bundle bytes must never change.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState
from quantide.migrations import restore_drill
from quantide.migrations.backup_bundle import (
    BundleError,
    create_profile_bundle,
    verify_profile_bundle,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.profile import require_current_profile
from quantide.migrations.restore_drill import (
    RestoreDrillError,
    restore_candidate_bundle,
)
from quantide.migrations.user_staging import LIMITATION_EMPTY_DIRECTORIES

ORDER = ("fixture-p", "STOCK-7", 1, 125.0, "ord-89")
MODEL = b"\x80\x00\xff\r\n\x1a"
FACTOR = b"VALUE = 151\n"
STRATEGY = b'NAME = "restore-fixture"\n'


def _profile(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    root = (tmp_path / "profile").resolve()
    config = root / "config"
    data = root / "data"
    factors = root / "factors-ext"
    strategies = root / "strategies-ext"
    for directory in (config, data, factors, strategies):
        directory.mkdir(mode=0o700, parents=True)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,?,?)",
            (str(factors), str(strategies)),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    (config / "models").mkdir()
    (config / "models" / "ref.bin").write_bytes(MODEL)
    (factors / "factor.py").write_bytes(FACTOR)
    (strategies / "strategy.py").write_bytes(STRATEGY)
    (strategies / "__init__.py").write_bytes(b"")
    return config, data, factors, strategies, root


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _make_bundle(tmp_path: Path):
    config, data, factors, strategies, root = _profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    tree = _tree(bundle)
    for directory in (config, data, factors, strategies):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    return bundle, tree


def test_restore_rehearsal_rebuilds_facts_and_passes_strict_inspector(tmp_path):
    bundle, tree = _make_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox-one").resolve()

    restored = restore_candidate_bundle(bundle, sandbox)

    assert restored.sandbox == sandbox
    assert restored.summary() == {
        "scope": "profile_bundle_restore_rehearsal",
        "complete_backup": False,
        "restore_ready": False,
        "files": 7,
        "limitations": [],
        "profile_id": restored.profile_id,
    }
    with sqlite3.connect(restored.config_home / "quantide.db") as connection:
        assert connection.execute(
            "SELECT portfolio_id,asset,side,shares,qtoid FROM orders"
        ).fetchall() == [ORDER]
        assert connection.execute(
            "SELECT app_home,factor_dir,strategy_dir FROM app_state WHERE id=1"
        ).fetchone() == (
            "",
            str(sandbox / "factors"),
            str(sandbox / "strategies"),
        )
    assert (restored.config_home / "models" / "ref.bin").read_bytes() == MODEL
    assert (sandbox / "factors" / "factor.py").read_bytes() == FACTOR
    assert (sandbox / "strategies" / "strategy.py").read_bytes() == STRATEGY
    assert (sandbox / "strategies" / "__init__.py").read_bytes() == b""

    inspection = require_current_profile(
        restored.config_home / "quantide.db",
        config_manifest_path=restored.config_home / "config_manifest.json",
        data_manifest_path=restored.data_home / "data_manifest.json",
        config_dir=restored.config_home,
        data_home=restored.data_home,
    )
    assert inspection.state is StorageState.CURRENT
    config_id = json.loads(
        (restored.config_home / "config_manifest.json").read_bytes()
    )["profile_id"]
    data_id = json.loads(
        (restored.data_home / "data_manifest.json").read_bytes()
    )["profile_id"]
    assert config_id == data_id == restored.profile_id

    # The original candidate bundle is byte-stable.
    assert _tree(bundle) == tree
    assert not (sandbox / "restore_complete.json").exists()


def test_same_bundle_restores_to_two_independent_sandboxes(tmp_path):
    bundle, _tree_before = _make_bundle(tmp_path)
    first = restore_candidate_bundle(bundle, (tmp_path / "sandbox-a").resolve())
    second = restore_candidate_bundle(bundle, (tmp_path / "sandbox-b").resolve())

    assert first.profile_id == second.profile_id
    assert first.factor_dir != second.factor_dir
    with sqlite3.connect(second.config_home / "quantide.db") as connection:
        assert connection.execute("SELECT qtoid FROM orders").fetchone() == ("ord-89",)


def test_app_home_is_relocated_into_the_sandbox(tmp_path):
    config, data, factors, strategies, _root = _profile(tmp_path)
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET app_home=? WHERE id=1", (str(data),)
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    for directory in (config, data, factors, strategies):
        os.rename(directory, directory.with_name(directory.name + "-gone"))

    sandbox = (tmp_path / "sandbox-home").resolve()
    restored = restore_candidate_bundle(bundle, sandbox)

    assert restored.app_home == str(sandbox / "data")
    with sqlite3.connect(restored.config_home / "quantide.db") as connection:
        assert connection.execute(
            "SELECT app_home FROM app_state WHERE id=1"
        ).fetchone() == (str(sandbox / "data"),)


def test_empty_workspace_settings_stay_empty_and_default_files_restore(tmp_path):
    config, data, _factors, _strategies, _root = _profile(tmp_path)
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET factor_dir='', strategy_dir='' WHERE id=1"
        )
    (config / "factors").mkdir()
    (config / "factors" / "local.py").write_bytes(B"VALUE = 2\n")
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    for directory in (config, data):
        os.rename(directory, directory.with_name(directory.name + "-gone"))

    restored = restore_candidate_bundle(bundle, (tmp_path / "sandbox-default").resolve())

    assert restored.factor_dir == ""
    assert restored.strategy_dir == ""
    assert (restored.config_home / "factors" / "local.py").read_bytes() == b"VALUE = 2\n"


def test_empty_directory_limitation_is_preserved(tmp_path):
    config, data, _factors, _strategies, _root = _profile(tmp_path)
    (config / "models" / "empty").mkdir()
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    verified = verify_profile_bundle(bundle)

    sandbox = (tmp_path / "sandbox-limit").resolve()
    restored = restore_candidate_bundle(bundle, sandbox)

    assert LIMITATION_EMPTY_DIRECTORIES in verified.limitations
    assert LIMITATION_EMPTY_DIRECTORIES in restored.limitations


def test_existing_sandbox_is_refused_without_writes(tmp_path):
    bundle, _tree_before = _make_bundle(tmp_path)
    sandbox = (tmp_path / "existing").resolve()
    sandbox.mkdir()
    marker = sandbox / "keep.txt"
    marker.write_bytes(b"keep")

    with pytest.raises(RestoreDrillError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "destination"
    assert marker.read_bytes() == b"keep"


def test_sandbox_overlapping_the_bundle_is_refused(tmp_path):
    bundle, tree = _make_bundle(tmp_path)

    with pytest.raises(RestoreDrillError) as caught:
        restore_candidate_bundle(bundle, bundle / "nested")

    assert caught.value.stage == "destination"
    assert _tree(bundle) == tree


def test_sandbox_in_source_checkout_is_refused(tmp_path):
    bundle, _tree_before = _make_bundle(tmp_path)
    repo = Path(__file__).resolve().parents[4]
    sandbox = repo / "should-never-exist-restore-drill"

    with pytest.raises(RestoreDrillError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "destination"
    assert not sandbox.exists()


def test_tampered_bundle_is_refused_before_creating_the_sandbox(tmp_path):
    bundle, _tree_before = _make_bundle(tmp_path)
    target = bundle / "user_files" / "config" / "models" / "ref.bin"
    target.write_bytes(b"tampered")
    sandbox = (tmp_path / "sandbox-tampered").resolve()

    with pytest.raises(BundleError):
        restore_candidate_bundle(bundle, sandbox)

    assert not sandbox.exists()


def _shared_bundle(tmp_path: Path, *, populated: bool = True):
    """Build a real shared-workspace bundle where factor owns the shared root."""
    config, data, factors, strategies, _root = _profile(tmp_path)
    shared = (tmp_path / "shared-ext").resolve()
    shared.mkdir()
    if populated:
        (shared / "code.py").write_bytes(b"VALUE = 3\n")
    # Same-named retained local copies for both workspaces.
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
    for directory in (config, data, factors, strategies, shared):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    return bundle, shared


def _shared_settings(result):
    with sqlite3.connect(result.config_home / "quantide.db") as connection:
        return connection.execute(
            "SELECT factor_dir,strategy_dir FROM app_state WHERE id=1"
        ).fetchone()


def test_shared_populated_workspace_restores_one_active_root_and_copies(tmp_path):
    bundle, _shared = _shared_bundle(tmp_path, populated=True)
    sandbox = (tmp_path / "sandbox-shared").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    factor, strategy = _shared_settings(result)
    shared_root = str(sandbox / "factors")
    assert factor == strategy == shared_root
    assert (Path(factor) / "code.py").read_bytes() == b"VALUE = 3\n"
    assert (result.config_home / "factors" / "local.py").read_bytes() == b"FACTOR_LOCAL\n"
    assert (
        result.config_home / "strategies" / "local.py"
    ).read_bytes() == b"STRATEGY_LOCAL\n"
    # Only one active copy of the shared file exists in the sandbox.
    copies = [
        path
        for path in sandbox.rglob("code.py")
        if path.is_file()
    ]
    assert copies == [Path(factor) / "code.py"]


def test_shared_empty_workspace_recreates_one_empty_active_root(tmp_path):
    bundle, _shared = _shared_bundle(tmp_path, populated=False)
    sandbox = (tmp_path / "sandbox-shared-empty").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    factor, strategy = _shared_settings(result)
    assert factor == strategy == str(sandbox / "factors")
    assert Path(factor).is_dir()
    assert not any(Path(factor).iterdir())
    assert (result.config_home / "factors" / "local.py").read_bytes() == b"FACTOR_LOCAL\n"
    assert (
        result.config_home / "strategies" / "local.py"
    ).read_bytes() == b"STRATEGY_LOCAL\n"


def test_shared_workspace_restores_to_two_independent_sandboxes(tmp_path):
    bundle, _shared = _shared_bundle(tmp_path, populated=True)
    first = restore_candidate_bundle(bundle, (tmp_path / "shared-a").resolve())
    second = restore_candidate_bundle(bundle, (tmp_path / "shared-b").resolve())

    assert _shared_settings(first)[0] == str(first.sandbox / "factors")
    assert _shared_settings(second)[0] == str(second.sandbox / "factors")
    assert first.profile_id == second.profile_id


def test_shared_workspace_with_mismatched_settings_is_refused(tmp_path):
    config, data, factors, strategies, _root = _profile(tmp_path)
    shared = (tmp_path / "shared-ext").resolve()
    shared.mkdir()
    (shared / "code.py").write_bytes(b"VALUE = 3\n")
    alias = str(shared).replace("/private/var/", "/var/", 1)
    if alias == str(shared):
        pytest.skip("no /var platform alias on this host")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=?, strategy_dir=? WHERE id=1",
            (str(shared), alias),
        )
    # The snapshot's two different non-empty strings contradict the shared
    # declaration. The writer now refuses to emit such a bundle because its own
    # offline verification would reject it, and no source is moved or touched.
    bundle = (tmp_path / "bundle").resolve()
    with pytest.raises(BundleError) as caught:
        create_profile_bundle(config, data, bundle)

    assert caught.value.stage == "manifest"
    assert not bundle.exists()


def test_shared_workspace_without_duplicate_evidence_is_refused(tmp_path):
    bundle, _shared = _shared_bundle(tmp_path, populated=True)
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    payload["excluded"] = [
        item for item in payload["excluded"] if item["category"] != "duplicate"
    ]
    manifest_path.write_bytes(json.dumps(payload).encode())
    sandbox = (tmp_path / "sandbox-no-dup").resolve()

    with pytest.raises(StorageGateError):
        restore_candidate_bundle(bundle, sandbox)

    assert not sandbox.exists()


def test_shared_workspace_with_active_local_file_is_refused(tmp_path):
    bundle, _shared = _shared_bundle(tmp_path, populated=True)
    sandbox = (tmp_path / "sandbox-active-local").resolve()

    # Forge a base-role local factor file while the duplicate evidence stays
    # intact; only the layout decision under test matters.
    payload = b"ACTIVE\n"
    digest = hashlib.sha256(payload).hexdigest()
    manifest = json.loads((bundle / "bundle_manifest.json").read_bytes())
    manifest["user_files"].append(
        {
            "path": "user_files/config/factors/active.py",
            "role": "user_factors",
            "origin": "staged_source_bytes",
            "bytes": len(payload),
            "sha256": digest,
        }
    )
    (bundle / "user_files" / "config" / "factors").mkdir(parents=True, exist_ok=True)
    (bundle / "user_files" / "config" / "factors" / "active.py").write_bytes(payload)
    (bundle / "bundle_manifest.json").write_bytes(json.dumps(manifest).encode())

    # A base-role local file contradicts the shared layout; verification refuses.
    with pytest.raises(BundleError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "manifest"
    assert not sandbox.exists()


def test_shared_sqlite_without_shared_manifest_is_refused(tmp_path):
    """A self-consistent non-shared manifest must not override equal SQLite settings.

    The real shared bundle is edited in JSON only: drop the strategy
    ``duplicate_source`` exclusion and the shared limitation, then relabel the
    retained local strategy file from ``user_strategies_local`` to
    ``user_strategies``. The verified SQLite snapshot still stores two equal
    non-empty paths, so the planner must refuse instead of restoring the local
    retained strategy as the active one.
    """
    bundle, _shared = _shared_bundle(tmp_path, populated=True)
    before = {
        path.relative_to(bundle).as_posix(): path.read_bytes()
        for path in bundle.rglob("*")
        if path.is_file()
    }
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    payload["excluded"] = [
        item for item in payload["excluded"] if item["category"] != "duplicate"
    ]
    payload["limitations"] = [
        item
        for item in payload["limitations"]
        if item != "shared_workspace_duplicate_roles"
    ]
    for item in payload["workspaces"]:
        if item["name"] == "strategies":
            item["kind"] = "external"
    for item in payload["user_files"]:
        if item["path"] == "user_files/config/strategies/local.py":
            item["role"] = "user_strategies"
    manifest_path.write_bytes(json.dumps(payload).encode())
    sandbox = (tmp_path / "sandbox-json-only").resolve()

    with pytest.raises(BundleError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "manifest"
    assert not sandbox.exists()
    after = {
        path.relative_to(bundle).as_posix(): path.read_bytes()
        for path in bundle.rglob("*")
        if path.is_file()
    }
    # Everything except the deliberately edited manifest is byte-stable.
    assert after["user_files/config/strategies/local.py"] == before[
        "user_files/config/strategies/local.py"
    ]
    assert after["user_files/config/factors/local.py"] == before[
        "user_files/config/factors/local.py"
    ]


def test_both_empty_settings_remain_two_implicit_defaults(tmp_path):
    """Two empty settings must not be mistaken for the shared-equal case."""
    bundle = _layout_bundle(
        tmp_path, {"mode": "implicit"}, {"mode": "implicit"}
    )
    result = restore_candidate_bundle(bundle, (tmp_path / "sandbox").resolve())

    assert _restored_settings(result)[1:] == ("", "")
    assert result.factor_dir == "" and result.strategy_dir == ""


def test_failure_midway_cleans_only_owned_artifacts(tmp_path, monkeypatch):
    bundle, _tree_before = _make_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox-fail").resolve()

    def fail(*_args, **_kwargs):
        raise RestoreDrillError("UNKNOWN", "injected", stage="content")

    monkeypatch.setattr(restore_drill, "_copy_user_files", fail)

    with pytest.raises(RestoreDrillError):
        restore_candidate_bundle(bundle, sandbox)

    assert not sandbox.exists()


def test_parent_symlink_alias_is_refused_with_zero_writes(tmp_path):
    bundle, _tree_before = _make_bundle(tmp_path)
    real = (tmp_path / "real-parent").resolve()
    real.mkdir()
    alias = (tmp_path / "alias-parent").resolve()
    alias.symlink_to(real, target_is_directory=True)
    sandbox = alias / "new-sandbox"

    with pytest.raises(RestoreDrillError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "destination"
    assert list(real.iterdir()) == []


def test_first_write_enospc_is_controlled_and_cleans_owned_artifacts(
    tmp_path, monkeypatch
):
    bundle, _tree_before = _make_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox-enospc").resolve()
    calls = {"count": 0}

    def fail_write(*_args, **_kwargs):
        calls["count"] += 1
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(restore_drill, "_write_all", fail_write)

    with pytest.raises(RestoreDrillError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert calls["count"] == 1
    assert caught.value.stage == "copy"
    assert not sandbox.exists()


def test_midway_foreign_replacement_is_preserved(tmp_path, monkeypatch):
    bundle, _tree_before = _make_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox-swap").resolve()
    foreign = b"foreign-replacement"

    def swap_then_fail(*_args, **_kwargs):
        database = sandbox / "config" / "quantide.db"
        # Create a sibling first so Linux filesystems cannot recycle the exact
        # same inode when replacing ``database``.
        replacement = sandbox / "config" / ".foreign-replacement.tmp"
        replacement.write_bytes(foreign)
        os.replace(replacement, database)
        raise RestoreDrillError("UNKNOWN", "injected", stage="content")

    monkeypatch.setattr(restore_drill, "_copy_user_files", swap_then_fail)

    with pytest.raises(RestoreDrillError):
        restore_candidate_bundle(bundle, sandbox)

    assert (sandbox / "config" / "quantide.db").read_bytes() == foreign


def test_missing_database_is_refused_without_creating_an_empty_sqlite(
    tmp_path, monkeypatch
):
    bundle, _tree_before = _make_bundle(tmp_path)
    sandbox = (tmp_path / "sandbox-nodb").resolve()
    original = restore_drill._copy_core

    def copy_then_drop_database(*args, **kwargs):
        original(*args, **kwargs)
        os.unlink(args[1] / "quantide.db")

    monkeypatch.setattr(restore_drill, "_copy_core", copy_then_drop_database)

    with pytest.raises(RestoreDrillError):
        restore_candidate_bundle(bundle, sandbox)

    assert not sandbox.exists()



def _layout_bundle(tmp_path: Path, factor: dict, strategy: dict):
    """Build a bundle for one workspace layout mode per workspace.

    Each mode is ``implicit`` (empty stored value), ``external`` (stored value
    outside config, optional same-named retained local copy) or ``local``
    (stored value pointing at the profile's own ``config/<name>``).
    """
    root = (tmp_path / "profile").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    stored: dict[str, str] = {}
    externals: list[Path] = []
    for name, spec in (("factors", factor), ("strategies", strategy)):
        local = config / name
        external = (tmp_path / f"ext-{name}").resolve()
        if spec["mode"] == "implicit":
            local.mkdir()
            (local / "entry.py").write_bytes(b"implicit\n")
            stored[name] = ""
        elif spec["mode"] == "external":
            external.mkdir()
            (external / "entry.py").write_bytes(b"external\n")
            stored[name] = str(external)
            externals.append(external)
            if spec.get("retained"):
                local.mkdir()
                (local / "entry.py").write_bytes(b"retained\n")
        elif spec["mode"] == "local":
            local.mkdir()
            (local / "entry.py").write_bytes(b"local\n")
            stored[name] = str(local)
        else:  # pragma: no cover - guard against typos in tests
            raise AssertionError(spec["mode"])
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,?,?)",
            (stored["factors"], stored["strategies"]),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    for directory in (config, data, *externals):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    return bundle


def _restored_settings(result) -> tuple[str, str, str]:
    with sqlite3.connect(result.config_home / "quantide.db") as connection:
        return connection.execute(
            "SELECT app_home,factor_dir,strategy_dir FROM app_state WHERE id=1"
        ).fetchone()


def _assert_workspace(result, name, mode, expected_bytes, retained=False):
    app_home, factor, strategy = _restored_settings(result)
    value = factor if name == "factors" else strategy
    if mode == "implicit":
        assert value == ""
        effective = result.config_home / name
    elif mode == "external":
        assert value == str(result.sandbox / name)
        effective = result.sandbox / name
    else:
        assert value == str(result.config_home / name)
        effective = result.config_home / name
    assert (effective / "entry.py").read_bytes() == expected_bytes
    if retained:
        assert (result.config_home / name / "entry.py").read_bytes() == b"retained\n"


def test_both_implicit_defaults_stay_empty(tmp_path):
    bundle = _layout_bundle(
        tmp_path, {"mode": "implicit"}, {"mode": "implicit"}
    )
    result = restore_candidate_bundle(bundle, (tmp_path / "sandbox").resolve())

    _assert_workspace(result, "factors", "implicit", b"implicit\n")
    _assert_workspace(result, "strategies", "implicit", b"implicit\n")
    assert _restored_settings(result)[1:] == ("", "")
    assert result.factor_dir == "" and result.strategy_dir == ""


def test_both_external_with_retained_local_copies(tmp_path):
    bundle = _layout_bundle(
        tmp_path,
        {"mode": "external", "retained": True},
        {"mode": "external", "retained": True},
    )
    result = restore_candidate_bundle(bundle, (tmp_path / "sandbox").resolve())

    _assert_workspace(
        result, "factors", "external", b"external\n", retained=True
    )
    _assert_workspace(
        result, "strategies", "external", b"external\n", retained=True
    )


def test_both_explicit_default_roots(tmp_path):
    bundle = _layout_bundle(
        tmp_path, {"mode": "local"}, {"mode": "local"}
    )
    result = restore_candidate_bundle(bundle, (tmp_path / "sandbox").resolve())

    _assert_workspace(result, "factors", "local", b"local\n")
    _assert_workspace(result, "strategies", "local", b"local\n")
    assert _restored_settings(result)[1:] == (
        str(result.config_home / "factors"),
        str(result.config_home / "strategies"),
    )


def test_mixed_external_factor_and_local_strategy(tmp_path):
    bundle = _layout_bundle(
        tmp_path,
        {"mode": "external"},
        {"mode": "local"},
    )
    result = restore_candidate_bundle(bundle, (tmp_path / "sandbox").resolve())

    _assert_workspace(result, "factors", "external", b"external\n")
    _assert_workspace(result, "strategies", "local", b"local\n")


def test_mixed_local_factor_and_external_strategy(tmp_path):
    bundle = _layout_bundle(
        tmp_path,
        {"mode": "local"},
        {"mode": "external", "retained": True},
    )
    result = restore_candidate_bundle(bundle, (tmp_path / "sandbox").resolve())

    _assert_workspace(result, "factors", "local", b"local\n")
    _assert_workspace(
        result, "strategies", "external", b"external\n", retained=True
    )


def test_empty_explicit_local_default_restores_to_config_dir(tmp_path):
    """An explicit default root that happens to be empty stays an explicit root."""
    root = (tmp_path / "profile").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    (config / "factors").mkdir()
    (config / "strategies").mkdir()
    (config / "strategies" / "kept.py").write_bytes(b"kept\n")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,?,?)",
            (str((config / "factors").resolve()), str((config / "strategies").resolve())),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    manifest = json.loads((bundle / "bundle_manifest.json").read_bytes())
    assert manifest["workspaces"] == [
        {"name": "factors", "kind": "local"},
        {"name": "strategies", "kind": "local"},
    ]
    for directory in (config, data):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    sandbox = (tmp_path / "sandbox-empty-local").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    factor_root = sandbox / "config" / "factors"
    assert factor_root.is_dir() and not any(factor_root.iterdir())
    assert (sandbox / "config" / "strategies" / "kept.py").read_bytes() == b"kept\n"
    assert _restored_settings(result)[1:] == (
        str(factor_root),
        str(sandbox / "config" / "strategies"),
    )


def test_empty_external_with_populated_local_other_side(tmp_path):
    """One empty external side and one populated explicit local side stay distinct."""
    root = (tmp_path / "profile").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    empty_external = (tmp_path / "ext-empty").resolve()
    empty_external.mkdir()
    (config / "strategies").mkdir()
    (config / "strategies" / "entry.py").write_bytes(b"local\n")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,?,?)",
            (str(empty_external), str((config / "strategies").resolve())),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    for directory in (config, data, empty_external):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    sandbox = (tmp_path / "sandbox-empty-mixed").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    assert (sandbox / "factors").is_dir() and not any((sandbox / "factors").iterdir())
    assert (sandbox / "config" / "strategies" / "entry.py").read_bytes() == b"local\n"
    assert _restored_settings(result)[1:] == (
        str(sandbox / "factors"),
        str(sandbox / "config" / "strategies"),
    )


def test_empty_external_root_restores_to_existing_sandbox_dir(tmp_path):
    """An empty but explicitly configured external root is a provable fact.

    The writer's checked plan records the factor workspace as external even
    though it holds no files, so restore recreates one empty active root at the
    sandbox location and persists that path; the empty strategy setting stays
    implicit. No source path is probed.
    """
    root = (tmp_path / "profile").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    empty_external = (tmp_path / "ext-empty").resolve()
    empty_external.mkdir()
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,?,?)",
            (str(empty_external), ""),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    manifest = json.loads((bundle / "bundle_manifest.json").read_bytes())
    assert manifest["workspaces"] == [
        {"name": "factors", "kind": "external"},
        {"name": "strategies", "kind": "implicit"},
    ]
    for directory in (config, data, empty_external):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    sandbox = (tmp_path / "sandbox-empty-external").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    active = sandbox / "factors"
    assert active.is_dir() and not any(active.iterdir())
    app_home, factor, strategy = _restored_settings(result)
    assert factor == str(active)
    assert strategy == ""
    assert app_home == ""


def test_missing_workspace_layout_facts_are_refused(tmp_path):
    """A bundle without the controlled layout facts is refused, not guessed."""
    bundle = _layout_bundle(
        tmp_path, {"mode": "external"}, {"mode": "local"}
    )
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    del payload["workspaces"]
    manifest_path.write_bytes(json.dumps(payload).encode())
    sandbox = (tmp_path / "sandbox-no-layout").resolve()

    with pytest.raises(BundleError):
        restore_candidate_bundle(bundle, sandbox)

    assert not sandbox.exists()


def test_contradictory_workspace_layout_fact_is_refused(tmp_path):
    """Declared kind contradicting the stored value and roles is refused."""
    bundle = _layout_bundle(
        tmp_path, {"mode": "external"}, {"mode": "local"}
    )
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    for item in payload["workspaces"]:
        if item["name"] == "strategies":
            item["kind"] = "external"
    manifest_path.write_bytes(json.dumps(payload).encode())
    sandbox = (tmp_path / "sandbox-bad-layout").resolve()

    with pytest.raises(BundleError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "manifest"
    assert not sandbox.exists()


def test_implicit_fact_with_non_empty_setting_is_refused(tmp_path):
    """A declared implicit kind cannot override a non-empty SQLite setting."""
    bundle = _layout_bundle(
        tmp_path, {"mode": "external"}, {"mode": "local"}
    )
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    for item in payload["workspaces"]:
        if item["name"] == "factors":
            item["kind"] = "implicit"
    manifest_path.write_bytes(json.dumps(payload).encode())
    sandbox = (tmp_path / "sandbox-bad-implicit").resolve()

    with pytest.raises(BundleError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "manifest"
    assert not sandbox.exists()


def test_empty_external_with_retained_local_copy_keeps_both(tmp_path):
    """An empty external active root may still keep a same-named retained copy."""
    root = (tmp_path / "profile").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    empty_external = (tmp_path / "ext-empty").resolve()
    empty_external.mkdir()
    (config / "factors").mkdir()
    (config / "factors" / "retained.py").write_bytes(b"retained\n")
    with sqlite3.connect(config / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id,factor_dir,strategy_dir) VALUES (1,?,?)",
            (str(empty_external), ""),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(config, data, bundle)
    manifest = json.loads((bundle / "bundle_manifest.json").read_bytes())
    assert manifest["workspaces"][0] == {"name": "factors", "kind": "external"}
    assert [
        item["role"]
        for item in manifest["user_files"]
        if item["path"].startswith("user_files/config/factors/")
    ] == ["user_factors_local"]
    for directory in (config, data, empty_external):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    sandbox = (tmp_path / "sandbox-empty-retained").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    assert (sandbox / "factors").is_dir() and not any((sandbox / "factors").iterdir())
    assert (
        sandbox / "config" / "factors" / "retained.py"
    ).read_bytes() == b"retained\n"
    assert _restored_settings(result)[1] == str(sandbox / "factors")


def test_old_bundle_without_layout_evidence_is_refused(tmp_path):
    """A pre-layout bundle version is refused instead of guessed."""
    bundle = _layout_bundle(
        tmp_path, {"mode": "implicit"}, {"mode": "implicit"}
    )
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    payload["bundle_version"] = 2
    del payload["workspaces"]
    manifest_path.write_bytes(json.dumps(payload).encode())
    sandbox = (tmp_path / "sandbox-old-format").resolve()

    with pytest.raises(BundleError):
        restore_candidate_bundle(bundle, sandbox)

    assert not sandbox.exists()


def _same_directory_profile(tmp_path: Path) -> Path:
    """Create a real same-directory v1 profile with business facts and market data."""
    root = (tmp_path / "same-profile").resolve()
    root.mkdir(mode=0o700)
    initialize_v1_profile(root, data_home=root, app_version="0.6.0")
    with sqlite3.connect(root / "quantide.db") as connection:
        connection.execute(
            "INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')"
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) "
            "VALUES (?,?,?,?,?)",
            ORDER,
        )
        connection.execute(
            "INSERT INTO trades (portfolio_id,tid,qtoid,asset,shares,price,amount,tm,side) "
            "VALUES ('fixture-p','trade-1','ord-89','STOCK-7',1,125.0,125.0,'2026-01-02',1)"
        )
        connection.execute(
            "INSERT INTO positions (portfolio_id,dt,asset,shares,avail,price,profit,mv) "
            "VALUES ('fixture-p','2026-01-02','STOCK-7',1,1,125.0,0.0,125.0)"
        )
    (root / "models").mkdir()
    (root / "models" / "ref.bin").write_bytes(MODEL)
    (root / "audit-reports").mkdir()
    (root / "audit-reports" / "report.json").write_text(
        '{"kind":"restore"}', encoding="utf-8"
    )
    # Default-excluded market data marker; it must never be copied.
    (root / "data").mkdir()
    (root / "data" / "market-marker.bin").write_bytes(b"MARKET-DATA")
    return root


def test_same_directory_profile_restores_config_equals_data(tmp_path):
    root = _same_directory_profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    created = create_profile_bundle(root, root, bundle)
    assert created.profile_layout == "same_directory"
    for entry in sorted(root.iterdir()):
        os.rename(entry, entry.with_name(entry.name + "-gone"))
    sandbox = (tmp_path / "sandbox-same").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    assert result.config_home == result.data_home == sandbox / "profile"
    assert result.app_home == ""
    assert (result.config_home / "models" / "ref.bin").read_bytes() == MODEL
    assert (
        result.config_home / "audit-reports" / "report.json"
    ).read_text(encoding="utf-8") == '{"kind":"restore"}'
    # Market data is default-excluded and never recreated in the sandbox.
    assert not (sandbox / "data").exists()
    assert not any(sandbox.rglob("market-marker.bin"))
    with sqlite3.connect(result.config_home / "quantide.db") as connection:
        assert connection.execute(
            "SELECT qtoid FROM orders"
        ).fetchall() == [("ord-89",)]
        assert connection.execute(
            "SELECT tid,asset,amount FROM trades"
        ).fetchall() == [("trade-1", "STOCK-7", 125.0)]
        assert connection.execute(
            "SELECT asset,shares FROM positions"
        ).fetchall() == [("STOCK-7", 1.0)]
    inspection = require_current_profile(
        result.config_home / "quantide.db",
        config_manifest_path=result.config_home / "config_manifest.json",
        data_manifest_path=result.data_home / "data_manifest.json",
        config_dir=result.config_home,
        data_home=result.data_home,
    )
    assert inspection.state is StorageState.CURRENT


def test_same_directory_profile_restores_to_two_sandboxes(tmp_path):
    root = _same_directory_profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(root, root, bundle)
    for entry in sorted(root.iterdir()):
        os.rename(entry, entry.with_name(entry.name + "-gone"))

    first = restore_candidate_bundle(bundle, (tmp_path / "same-a").resolve())
    second = restore_candidate_bundle(bundle, (tmp_path / "same-b").resolve())

    assert first.config_home == first.data_home == first.sandbox / "profile"
    assert second.config_home == second.data_home == second.sandbox / "profile"
    assert first.profile_id == second.profile_id
    assert first.factor_dir == first.strategy_dir == ""
    assert first.app_home == second.app_home == ""


def test_separate_layout_fact_is_recorded_for_separate_profile(tmp_path):
    config, data, *_rest = _profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    created = create_profile_bundle(config, data, bundle)
    assert created.profile_layout == "separate"


def test_invalid_profile_layout_fact_is_refused(tmp_path):
    root = _same_directory_profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(root, root, bundle)
    manifest_path = bundle / "bundle_manifest.json"
    payload = json.loads(manifest_path.read_bytes())
    payload["profile_layout"] = "mystery"
    manifest_path.write_bytes(json.dumps(payload).encode())
    for entry in sorted(root.iterdir()):
        os.rename(entry, entry.with_name(entry.name + "-gone"))
    sandbox = (tmp_path / "sandbox-layout-invalid").resolve()

    with pytest.raises(BundleError) as caught:
        restore_candidate_bundle(bundle, sandbox)

    assert caught.value.stage == "manifest"
    assert not sandbox.exists()


def test_same_directory_restore_is_discoverable_by_startup_guard(tmp_path):
    """The restored same-root profile must resolve via the real startup guard."""
    from quantide.migrations.startup import inspect_startup_profile

    root = _same_directory_profile(tmp_path)
    bundle = (tmp_path / "bundle").resolve()
    create_profile_bundle(root, root, bundle)
    for entry in sorted(root.iterdir()):
        os.rename(entry, entry.with_name(entry.name + "-gone"))
    sandbox = (tmp_path / "sandbox-guard").resolve()

    result = restore_candidate_bundle(bundle, sandbox)
    profile = inspect_startup_profile(result.config_home)

    assert profile.fresh is False
    assert profile.data_home == result.config_home == result.data_home
    assert profile.inspection is not None
    assert profile.inspection.state is StorageState.CURRENT


def test_same_directory_with_external_workspace_and_app_home(tmp_path):
    """A same-root profile with an external strategy root and app_home round-trips."""
    root = _same_directory_profile(tmp_path)
    external = (tmp_path / "ext-strategies").resolve()
    external.mkdir()
    (external / "strategy.py").write_bytes(STRATEGY)
    (root / "factors").mkdir()
    (root / "factors" / "local.py").write_bytes(FACTOR)
    with sqlite3.connect(root / "quantide.db") as connection:
        connection.execute(
            "UPDATE app_state SET app_home=?, factor_dir=?, strategy_dir=? WHERE id=1",
            (str(root), str((root / "factors").resolve()), str(external)),
        )
    bundle = (tmp_path / "bundle").resolve()
    created = create_profile_bundle(root, root, bundle)
    assert created.profile_layout == "same_directory"
    for directory in (root, external):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    sandbox = (tmp_path / "sandbox-same-external").resolve()

    result = restore_candidate_bundle(bundle, sandbox)

    assert result.config_home == result.data_home == sandbox / "profile"
    assert result.app_home == str(sandbox / "profile")
    assert result.factor_dir == str(sandbox / "profile" / "factors")
    assert result.strategy_dir == str(sandbox / "strategies")
    assert (sandbox / "profile" / "factors" / "local.py").read_bytes() == FACTOR
    assert (sandbox / "strategies" / "strategy.py").read_bytes() == STRATEGY
    assert not (sandbox / "data").exists()
