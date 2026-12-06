"""Real-file tests for the read-only backup inventory plan.

Every fixture is created under pytest's temporary directory. The planner must
never write to, delete from or checkpoint a source profile. The fail-closed
cases (wrong-type defaults, special files, nested roots, ambiguous names) are
covered with real files; the FIFO case is bounded by a subprocess timeout.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations.backup_inventory import (
    CATEGORY_DUPLICATE,
    CATEGORY_EXCLUDED,
    CATEGORY_UNRESOLVED,
    CONFIG_REGISTRATIONS,
    REASON_LOCAL_TARGET_REGISTRY,
    REASON_LOGS,
    REASON_MARKET_DATA,
    REASON_MISSING,
    REASON_NESTED_WORKSPACE,
    REASON_NOT_DIRECTORY,
    REASON_NOT_REGULAR_FILE,
    REASON_POSSIBLE_SIDECAR,
    REASON_REBUILDABLE_CACHE,
    REASON_RELATIVE,
    REASON_SECRET,
    REASON_SYMLINK,
    REASON_UNREACHABLE_PREFIX,
    REASON_UNRECOGNIZED,
    REASON_UNSAFE,
    InventoryError,
    plan_profile_inventory,
)
from quantide.migrations.initialize import initialize_v1_profile

ORACLE = ("p1", "AAPL", 1, 10.0, "order-1")

REPO_ROOT = Path(__file__).resolve().parents[4]

FIFO_SCRIPT = (
    "import json, sys\n"
    "from quantide.migrations.backup_inventory import plan_profile_inventory\n"
    "plan = plan_profile_inventory(sys.argv[1], sys.argv[2])\n"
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
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) VALUES (?, ?, ?, ?, ?)",
            ORACLE,
        )
    return config, data


def _set_directories(config: Path, factor: str, strategy: str) -> None:
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(
            "UPDATE app_state SET factor_dir = ?, strategy_dir = ? WHERE id = 1",
            (factor, strategy),
        )


def _set_column(config: Path, column: str, value: str) -> None:
    assert column in {"factor_dir", "strategy_dir"}
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(f"UPDATE app_state SET {column} = ? WHERE id = 1", (value,))


def _canonical_root(tmp_path: Path) -> Path:
    """Resolve the platform temp alias so fixtures never hide an OS-level symlink."""
    root = (tmp_path / "canonical").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _by_role(plan, role: str):
    return [item for item in plan.items if item.role == role]


def _exclusion(plan, role: str):
    matches = [item for item in plan.exclusions if item.role == role]
    assert len(matches) == 1, [item.role for item in plan.exclusions]
    return matches[0]


def _has_role(plan, role: str) -> bool:
    return any(item.role == role for item in (*plan.items, *plan.exclusions))


def _write(path: Path, payload: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return path


def test_default_profile_plan_is_read_only_stable_and_core_complete(tmp_path):
    config, data = _profile(tmp_path)
    before = (_tree(config), _tree(data))

    plan = plan_profile_inventory(config, data)
    again = plan_profile_inventory(config, data)

    assert (_tree(config), _tree(data)) == before
    assert plan.items == again.items
    assert plan.exclusions == again.exclusions
    assert [item.relative_path for item in plan.items] == sorted(
        item.relative_path for item in plan.items
    )

    roles = {item.role for item in plan.items}
    assert {"database", "config_manifest", "data_manifest"} <= roles
    database = _by_role(plan, "database")[0]
    assert database.relative_path == "config/quantide.db"
    assert database.kind == "file"
    assert database.files[0].sha256
    assert database.bytes == (config / "quantide.db").stat().st_size

    market = _exclusion(plan, "market_data")
    assert market.reason == REASON_MARKET_DATA
    assert market.category == CATEGORY_EXCLUDED
    assert plan.coverage_complete is True


def test_summary_omits_absolute_paths_and_secrets(tmp_path):
    config, data = _profile(tmp_path)
    external = tmp_path / "private-factors"
    _write(external / "my_factor.py", "TOKEN = 'LEAK-ME'\n")
    _set_directories(config, str(external), "")
    _write(config / "logs" / "development.log", "SECRET-LOG")
    _write(config / "samples" / "v1" / "daily.parquet", "cache")
    _write(config / ".session-key", "super-secret")
    _write(config / "providers" / "registry.json", "{}")
    plan = plan_profile_inventory(config, data)

    summary = plan.summary()
    encoded = json.dumps(summary, ensure_ascii=False)

    assert str(tmp_path) not in encoded
    assert str(external) not in encoded
    assert "SECRET-LOG" not in encoded
    assert "super-secret" not in encoded
    assert "LEAK-ME" not in encoded
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["market_data"] == {
        "included": False,
        "reason": REASON_MARKET_DATA,
    }
    assert summary["scope"] == "profile_inventory"
    assert any(item["path"] == "user-files/factors" for item in summary["items"])


def test_config_facts_and_rebuildable_exclusions_are_classified(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "providers" / "registry.json", "{}")
    _write(config / "extensions" / "quote_provider.py", "def create_publisher(): ...")
    _write(config / "models" / "latest.json", "{}")
    _write(config / "backtest_logs" / "p1.jsonl", "{}\n")
    _write(config / "audit-reports" / "run-1.json", "{}")
    _write(config / "factor-tracking" / "state.json", "{}")
    _write(config / "strategies" / "strategy_reports.json", "{}")
    _write(config / "strategy_runtimes.json", "{}")
    _write(config / "consistency_report.json", "{}")
    _write(config / "logs" / "development.log", "log")
    _write(config / "samples" / "v1" / "daily.parquet", "cache")
    _write(config / "market-snapshots" / "2026-12-03.json", "{}")
    _write(config / "baostock-budget.json", "{}")
    _write(config / ".quantide.pid", "123")
    _write(config / "quantide.initialize.lock", "")
    _write(config / ".quantide.pid.lock", "")
    _write(config / "quantide.migrate.lock", "")

    plan = plan_profile_inventory(config, data)

    roles = {item.role for item in plan.items}
    assert {
        "provider_registry",
        "user_extensions",
        "model_metadata",
        "backtest_logs",
        "audit_reports",
        "factor_tracking",
        "user_strategies",
        "strategy_runtimes",
        "consistency_report",
    } <= roles

    excluded = {item.role: item for item in plan.exclusions}
    assert excluded["logs"].reason == REASON_LOGS
    assert excluded["installed_samples"].reason == REASON_REBUILDABLE_CACHE
    assert excluded["market_snapshots"].reason == REASON_REBUILDABLE_CACHE
    assert excluded["baostock_budget"].reason
    assert excluded["pid_file"].reason
    assert excluded["profile_lock"].reason
    assert excluded["instance_lock"].reason
    assert excluded["migration_lock"].reason
    assert plan.coverage_complete is True


def test_name_matching_sidecar_in_tree_is_unresolved_not_dropped(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "extensions" / "scratch.db-wal", "wal")
    _write(config / "extensions" / "ok.py", "VALUE = 1\n")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_extensions")
    assert exclusion.reason == REASON_POSSIBLE_SIDECAR
    assert exclusion.category == CATEGORY_UNRESOLVED
    extension = _by_role(plan, "user_extensions")[0]
    assert [item.path for item in extension.files] == ["config/extensions/ok.py"]
    assert plan.coverage_complete is False


def test_database_sidecar_makes_the_profile_not_stopped(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "quantide.db-wal", "wal")

    with pytest.raises(InventoryError) as caught:
        plan_profile_inventory(config, data)

    assert caught.value.stage == "source"


def test_external_factor_and_strategy_dirs_are_planned_from_this_profile(tmp_path):
    config, data = _profile(tmp_path)
    factors = tmp_path / "external-factors"
    strategies = tmp_path / "external-strategies"
    _write(factors / "my_factor.py", "VALUE = 1\n")
    _write(strategies / "my_strategy.py", "VALUE = 2\n")
    _set_directories(config, str(factors), str(strategies))

    plan = plan_profile_inventory(config, data)

    factor_item = _by_role(plan, "user_factors")
    strategy_item = _by_role(plan, "user_strategies")
    assert factor_item[0].relative_path == "user-files/factors"
    assert strategy_item[0].relative_path == "user-files/strategies"
    assert [item.path for item in factor_item[0].files] == ["user-files/factors/my_factor.py"]
    assert [item.path for item in strategy_item[0].files] == [
        "user-files/strategies/my_strategy.py"
    ]


def test_empty_persisted_dirs_use_this_profiles_default_not_global_settings(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "local.py", "VALUE = 1\n")
    _write(config / "strategies" / "local.py", "VALUE = 2\n")
    _set_directories(config, "", "")

    plan = plan_profile_inventory(config, data)

    assert _by_role(plan, "user_factors")[0].relative_path == "config/factors"
    assert _by_role(plan, "user_strategies")[0].relative_path == "config/strategies"
    assert _by_role(plan, "user_factors")[0].files[0].path == "config/factors/local.py"


@pytest.mark.parametrize(
    ("role", "name"),
    [("user_factors", "factors"), ("user_strategies", "strategies")],
)
def test_default_workspace_regular_file_is_unresolved(tmp_path, role, name):
    config, data = _profile(tmp_path)
    (config / name).write_text("not a directory", encoding="utf-8")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, role)
    assert exclusion.reason == REASON_NOT_DIRECTORY
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert not _by_role(plan, role)
    assert plan.coverage_complete is False


def test_missing_default_workspaces_are_allowed(tmp_path):
    config, data = _profile(tmp_path)

    plan = plan_profile_inventory(config, data)

    assert not _by_role(plan, "user_factors")
    assert not _by_role(plan, "user_strategies")
    assert not _has_role(plan, "user_factors")
    assert not _has_role(plan, "user_strategies")
    assert plan.coverage_complete is True


@pytest.mark.parametrize(
    ("role", "column"),
    [("user_factors", "factor_dir"), ("user_strategies", "strategy_dir")],
)
def test_nul_in_persisted_path_is_controlled_unsafe(tmp_path, role, column):
    config, data = _profile(tmp_path)
    raw = f"{tmp_path / 'mid'}\x00dle/ws"
    _set_column(config, column, raw)

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, role)
    assert exclusion.reason == REASON_UNSAFE
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert "\x00" not in encoded
    assert str(tmp_path) not in encoded


def test_symlinked_ancestor_of_external_workspace_is_refused(tmp_path):
    base = _canonical_root(tmp_path)
    config, data = _profile(base / "profile")
    real = base / "real"
    inner = real / "inner"
    inner.mkdir(parents=True)
    (inner / "fact.py").write_text("TOKEN = 'ANCESTOR-SECRET'\n", encoding="utf-8")
    alias = base / "alias"
    alias.symlink_to(real, target_is_directory=True)
    _set_directories(config, str(alias / "inner"), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_SYMLINK
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert not _by_role(plan, "user_factors")
    assert plan.coverage_complete is False
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert str(base) not in encoded
    assert str(alias) not in encoded
    assert "fact.py" not in encoded
    assert "ANCESTOR-SECRET" not in encoded


def test_dotdot_after_symlink_ancestor_still_refused(tmp_path):
    base = _canonical_root(tmp_path)
    config, data = _profile(base / "profile")
    real = base / "real"
    inner = real / "inner"
    inner.mkdir(parents=True)
    (inner / "fact.py").write_text("VALUE = 1\n", encoding="utf-8")
    alias = base / "alias"
    alias.symlink_to(real, target_is_directory=True)
    _set_directories(config, str(alias / ".." / "real" / "inner"), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_SYMLINK
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert not _by_role(plan, "user_factors")


def test_direct_canonical_external_workspace_is_still_planned(tmp_path):
    base = _canonical_root(tmp_path)
    config, data = _profile(base / "profile")
    external = base / "external-factors"
    _write(external / "my_factor.py", "VALUE = 1\n")
    _set_directories(config, str(external), "")

    plan = plan_profile_inventory(config, data)

    assert plan.coverage_complete is True
    assert [item.path for item in _by_role(plan, "user_factors")[0].files] == [
        "user-files/factors/my_factor.py"
    ]


@pytest.mark.parametrize(
    ("role", "column"),
    [("user_factors", "factor_dir"), ("user_strategies", "strategy_dir")],
)
def test_unreachable_prefix_is_not_resolved_past(tmp_path, role, column):
    base = _canonical_root(tmp_path)
    config, data = _profile(base / "profile")
    real = base / "real"
    inner = real / "inside"
    inner.mkdir(parents=True)
    target = inner / "TARGET_SECRET.py"
    target.write_text("SECRET = 'TARGET-VALUE'\n", encoding="utf-8")
    alias = base / "alias"
    alias.symlink_to(real, target_is_directory=True)
    raw = str(base / "missing_prefix" / ".." / "alias" / "inside")
    if os.name != "nt":
        assert Path(raw).is_dir() is False
    _set_column(config, column, raw)

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, role)
    assert exclusion.reason == REASON_UNREACHABLE_PREFIX
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False
    assert not _by_role(plan, role)
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert str(base) not in encoded
    assert str(alias) not in encoded
    assert "missing_prefix" not in encoded
    assert "TARGET_SECRET" not in encoded
    assert "TARGET-VALUE" not in encoded
    assert target.is_file()  # target still exists; it was simply never read


@pytest.mark.parametrize(
    ("role", "column"),
    [("user_factors", "factor_dir"), ("user_strategies", "strategy_dir")],
)
def test_regular_file_prefix_is_not_resolved_past(tmp_path, role, column):
    base = _canonical_root(tmp_path)
    config, data = _profile(base / "profile")
    real = base / "real"
    inner = real / "inside"
    inner.mkdir(parents=True)
    target = inner / "TARGET_SECRET.py"
    target.write_text("SECRET = 'TARGET-VALUE'\n", encoding="utf-8")
    alias = base / "alias"
    alias.symlink_to(real, target_is_directory=True)
    blocker = base / "regular_file"
    blocker.write_text("not a directory\n", encoding="utf-8")
    raw = str(blocker / ".." / "alias" / "inside")
    if os.name != "nt":
        assert Path(raw).is_dir() is False
    _set_column(config, column, raw)

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, role)
    assert exclusion.reason == REASON_UNREACHABLE_PREFIX
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False
    assert not _by_role(plan, role)
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert str(base) not in encoded
    assert str(blocker) not in encoded
    assert "TARGET_SECRET" not in encoded
    assert "TARGET-VALUE" not in encoded
    assert target.is_file()


@pytest.mark.skipif(
    not Path("/tmp").is_symlink(),
    reason="needs a root-level platform symlink such as macOS /tmp",
)
@pytest.mark.skipif(os.name == "nt", reason="POSIX /tmp system alias test")
def test_platform_root_alias_is_compatible_but_nested_user_symlink_is_not(tmp_path):
    # /tmp is a privileged platform alias; a user-created symlink below it must
    # still be refused. Both fixtures live under the real /tmp alias path.
    base = Path(tempfile.mkdtemp(prefix="alias-", dir="/tmp"))
    try:
        config, data = _profile(base / "direct")
        external = base / "external-factors"
        _write(external / "my_factor.py", "VALUE = 1\n")
        _set_directories(config, str(external), "")
        direct = plan_profile_inventory(config, data)
        assert direct.coverage_complete is True

        nested_config, nested_data = _profile(base / "nested")
        real = base / "real"
        (real / "inner").mkdir(parents=True)
        (real / "inner" / "fact.py").write_text("SECRET = 1\n", encoding="utf-8")
        alias = base / "alias"
        alias.symlink_to(real, target_is_directory=True)
        _set_directories(nested_config, str(alias / "inner"), "")
        nested = plan_profile_inventory(nested_config, nested_data)
        exclusion = _exclusion(nested, "user_factors")
        assert exclusion.reason == REASON_SYMLINK
        assert nested.coverage_complete is False
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_explicit_default_workspace_regular_file_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    (config / "factors").write_text("not a directory", encoding="utf-8")
    _set_directories(config, str(config / "factors"), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_NOT_DIRECTORY
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_broken_symlink_default_workspace_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    (config / "factors").symlink_to(config / "does-not-exist")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_SYMLINK
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_unresolvable_home_directory_is_controlled(tmp_path):
    config, data = _profile(tmp_path)
    _set_directories(config, "~definitely-no-such-account-xyz/ws", "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_UNSAFE
    assert exclusion.category == CATEGORY_UNRESOLVED
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert "definitely-no-such-account-xyz" not in encoded


def test_symlink_loop_external_directory_is_controlled(tmp_path):
    config, data = _profile(tmp_path)
    first = tmp_path / "loop-a"
    second = tmp_path / "loop-b"
    first.symlink_to(second)
    second.symlink_to(first)
    _set_directories(config, str(first), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_SYMLINK
    assert exclusion.category == CATEGORY_UNRESOLVED


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
@pytest.mark.timeout(30)
def test_fact_tree_fifo_is_unresolved_without_blocking(tmp_path):
    config, data = _profile(tmp_path)
    extensions = config / "extensions"
    _write(extensions / "ok.py", "VALUE = 1\n")
    os.mkfifo(extensions / "pipe")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if part
    )

    completed = subprocess.run(
        [sys.executable, "-c", FIFO_SCRIPT, str(config), str(data)],
        capture_output=True,
        text=True,
        timeout=2.0,
        cwd=str(REPO_ROOT),
        env=env,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    summary = json.loads(completed.stdout.strip().splitlines()[-1])
    assert summary["coverage_complete"] is False
    extension = next(item for item in summary["items"] if item["role"] == "user_extensions")
    assert extension["files"] == 1
    assert any(
        item["role"] == "user_extensions"
        and item["reason"] == REASON_NOT_REGULAR_FILE
        and item["category"] == CATEGORY_UNRESOLVED
        for item in summary["excluded"]
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not enforced on Windows")
def test_unreadable_fact_tree_is_unresolved_not_raised(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores POSIX permission bits")
    config, data = _profile(tmp_path)
    providers = config / "providers"
    _write(providers / "registry.json", "{}")
    providers.chmod(0o000)
    try:
        plan = plan_profile_inventory(config, data)
    finally:
        providers.chmod(0o700)

    exclusion = _exclusion(plan, "provider_registry")
    assert exclusion.reason == "unreadable"
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not enforced on Windows")
def test_unlistable_config_root_is_unresolved_not_raised(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores POSIX permission bits")
    config, data = _profile(tmp_path)
    # Execute-only: core files stay readable, but the directory cannot be listed.
    config.chmod(0o300)
    try:
        plan = plan_profile_inventory(config, data)
    finally:
        config.chmod(0o700)

    exclusion = _exclusion(plan, "config_home")
    assert exclusion.reason == "unreadable"
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


@pytest.mark.parametrize("factors_is_outer", [True, False])
def test_nested_external_workspaces_are_unresolved(tmp_path, factors_is_outer):
    config, data = _profile(tmp_path)
    root = tmp_path / "shared-ws"
    _write(root / "shared.py", "VALUE = 1\n")
    _write(root / "factors" / "f.py", "VALUE = 2\n")
    _write(root / "strategies" / "s.py", "VALUE = 3\n")
    factors = root if factors_is_outer else root / "factors"
    strategies = root / "strategies" if factors_is_outer else root
    _set_directories(config, str(factors), str(strategies))

    plan = plan_profile_inventory(config, data)

    for role in ("user_factors", "user_strategies"):
        exclusion = _exclusion(plan, role)
        assert exclusion.reason == REASON_NESTED_WORKSPACE
        assert exclusion.category == CATEGORY_UNRESOLVED
        assert not _by_role(plan, role)
    assert plan.coverage_complete is False


def test_lock_named_user_file_is_covered_and_sidecar_named_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "requirements.lock", "pkg==1.0\n")
    _write(config / "factors" / "user-notes-wal", "notes")

    plan = plan_profile_inventory(config, data)

    factors = _by_role(plan, "user_factors")[0]
    paths = [item.path for item in factors.files]
    assert "config/factors/requirements.lock" in paths
    assert "config/factors/user-notes-wal" not in paths
    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_POSSIBLE_SIDECAR
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_session_key_like_file_in_tree_is_unresolved_without_content(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / ".session-key", "TREE-SECRET-VALUE")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_SECRET
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert not _by_role(plan, "user_factors")[0].files
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert "TREE-SECRET-VALUE" not in encoded
    assert plan.coverage_complete is False


def test_top_level_unknown_lock_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "custom.lock", "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "lock_file")
    assert exclusion.reason == REASON_UNRECOGNIZED
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_missing_external_directory_is_reported_not_silently_dropped(tmp_path):
    config, data = _profile(tmp_path)
    missing = tmp_path / "absent-factors"
    _set_directories(config, str(missing), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_MISSING
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_relative_persisted_directory_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _set_directories(config, "relative/factors", "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_RELATIVE
    assert exclusion.category == CATEGORY_UNRESOLVED


def test_symlinked_external_directory_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    real = tmp_path / "real-factors"
    real.mkdir()
    alias = tmp_path / "alias-factors"
    alias.symlink_to(real, target_is_directory=True)
    _set_directories(config, str(alias), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.reason == REASON_SYMLINK
    assert exclusion.category == CATEGORY_UNRESOLVED


def test_directory_inside_profile_root_is_refused_as_overlap(tmp_path):
    config, data = _profile(tmp_path)
    inside = data / "nested-factors"
    inside.mkdir()
    _set_directories(config, str(inside), "")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "user_factors")
    assert exclusion.category == CATEGORY_UNRESOLVED


def test_symlink_inside_a_tree_is_unresolved_and_not_followed(tmp_path):
    config, data = _profile(tmp_path)
    outside = _write(tmp_path / "outside" / "secret.txt", "outside-secret")
    _write(config / "extensions" / "ok.py", "VALUE = 1\n")
    (config / "extensions" / "leak.py").symlink_to(outside)

    plan = plan_profile_inventory(config, data)

    extension = _by_role(plan, "user_extensions")[0]
    assert [item.path for item in extension.files] == ["config/extensions/ok.py"]
    symlink = _exclusion(plan, "user_extensions")
    assert symlink.reason == REASON_SYMLINK
    assert symlink.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_remaining_config_fact_files_are_planned(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "wind-tunnel-records.json", "{}")
    _write(config / "backtest-audit-bindings.json", "{}")
    _write(config / "monthly-intents.json", "{}")

    plan = plan_profile_inventory(config, data)

    by_role = {item.role: item for item in plan.items}
    assert by_role["factor_wind_tunnel_records"].relative_path == (
        "config/wind-tunnel-records.json"
    )
    assert by_role["backtest_audit_bindings"].relative_path == (
        "config/backtest-audit-bindings.json"
    )
    assert by_role["monthly_intents"].relative_path == "config/monthly-intents.json"


def test_unrecognized_config_content_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "mystery.bin", "?")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "unrecognized")
    assert exclusion.reason == REASON_UNRECOGNIZED
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_same_directory_profile_excludes_market_data_subtree(tmp_path):
    config = _profile_same_directory(tmp_path)
    _write(config / "data" / "bars" / "daily" / "000001.parquet", "bars")

    plan = plan_profile_inventory(config, config)

    market = _exclusion(plan, "market_data")
    assert market.relative_path == "data"
    assert market.category == CATEGORY_EXCLUDED
    assert not any("bars" in item.relative_path for item in plan.items)


def test_duplicate_configured_directory_is_deduplicated(tmp_path):
    config, data = _profile(tmp_path)
    shared = tmp_path / "shared-workspace"
    _write(shared / "code.py", "VALUE = 1\n")
    _set_directories(config, str(shared), str(shared))

    plan = plan_profile_inventory(config, data)

    assert len(_by_role(plan, "user_factors")) == 1
    duplicate = _exclusion(plan, "user_strategies")
    assert duplicate.category == CATEGORY_DUPLICATE
    assert duplicate.reason


def test_plan_does_not_touch_source_bytes(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "providers" / "registry.json", "{}")
    _write(config / "extensions" / "quote_provider.py", "VALUE = 1\n")
    before = (_tree(config), _tree(data))

    plan_profile_inventory(config, data)
    plan_profile_inventory(config, data)

    assert (_tree(config), _tree(data)) == before


def test_mismatched_profile_pairing_is_refused(tmp_path):
    config_a, data_a = _profile(tmp_path / "a")
    config_b, _data_b = _profile(tmp_path / "b")

    with pytest.raises(InventoryError) as caught:
        plan_profile_inventory(config_b, data_a)

    assert caught.value.stage == "source"


def test_source_with_sidecar_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "quantide.db-journal", "leftover")

    with pytest.raises(InventoryError) as caught:
        plan_profile_inventory(config, data)

    assert caught.value.stage == "source"


def test_symlinked_source_root_is_refused(tmp_path):
    config, data = _profile(tmp_path)
    alias = tmp_path / "config-alias"
    alias.symlink_to(config, target_is_directory=True)

    with pytest.raises(InventoryError) as caught:
        plan_profile_inventory(alias, data)

    assert caught.value.stage == "path"


def _profile_same_directory(tmp_path: Path) -> Path:
    root = tmp_path / "profile"
    root.mkdir(parents=True, exist_ok=True)
    initialize_v1_profile(root, app_version="0.6.0")
    return root


def test_persisted_directories_come_only_from_the_inspected_profile(tmp_path):
    config_a, data_a = _profile(tmp_path / "a")
    config_b, data_b = _profile(tmp_path / "b")
    external = tmp_path / "a-factors"
    _write(external / "only_a.py", "VALUE = 1\n")
    _set_directories(config_a, str(external), "")

    plan_a = plan_profile_inventory(config_a, data_a)
    plan_b = plan_profile_inventory(config_b, data_b)

    assert _by_role(plan_a, "user_factors")[0].files[0].path == ("user-files/factors/only_a.py")
    assert not _by_role(plan_b, "user_factors")


def test_local_and_external_workspaces_are_both_planned(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "factors" / "local.py", "VALUE = 1\n")
    external = tmp_path / "external-factors"
    _write(external / "remote.py", "VALUE = 2\n")
    _set_directories(config, str(external), "")

    plan = plan_profile_inventory(config, data)

    assert [item.path for item in _by_role(plan, "user_factors_local")[0].files] == [
        "config/factors/local.py"
    ]
    assert [item.path for item in _by_role(plan, "user_factors")[0].files] == [
        "user-files/factors/remote.py"
    ]


def test_fact_path_of_the_wrong_kind_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    (config / "models").write_text("not a directory", encoding="utf-8")
    (config / "consistency_report.json").mkdir()

    plan = plan_profile_inventory(config, data)

    reasons = {item.role: item for item in plan.exclusions}
    assert reasons["model_metadata"].category == CATEGORY_UNRESOLVED
    assert reasons["consistency_report"].category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_workspace_layout_facts_record_each_supported_kind(tmp_path):
    """The plan exposes one controlled layout fact per workspace, no paths."""
    config, data = _profile(tmp_path)
    (config / "strategies").mkdir()
    external = (tmp_path / "external-factors").resolve()
    external.mkdir()
    _set_directories(config, str(external), "")

    plan = plan_profile_inventory(config, data)

    assert [(item.name, item.kind) for item in plan.workspaces] == [
        ("factors", "external"),
        ("strategies", "implicit"),
    ]
    encoded = json.dumps(plan.summary(), ensure_ascii=False)
    assert str(external) not in encoded
    assert str(tmp_path) not in encoded


def test_shared_workspace_layout_fact_is_recorded(tmp_path):
    config, data = _profile(tmp_path)
    shared = (tmp_path / "shared").resolve()
    shared.mkdir()
    (shared / "code.py").write_text("VALUE = 1\n", encoding="utf-8")
    _set_directories(config, str(shared), str(shared))

    plan = plan_profile_inventory(config, data)

    assert [(item.name, item.kind) for item in plan.workspaces] == [
        ("factors", "external"),
        ("strategies", "shared"),
    ]


def test_empty_explicit_default_and_empty_external_layout_facts(tmp_path):
    """Empty-but-existing explicit roots keep their explicit local/external kind."""
    config, data = _profile(tmp_path)
    (config / "factors").mkdir()
    empty_external = (tmp_path / "empty-external").resolve()
    empty_external.mkdir()
    _set_directories(config, str((config / "factors").resolve()), str(empty_external))

    plan = plan_profile_inventory(config, data)

    assert [(item.name, item.kind) for item in plan.workspaces] == [
        ("factors", "local"),
        ("strategies", "external"),
    ]


def test_unreadable_file_inside_a_fact_tree_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    blocked = _write(config / "providers" / "registry.json", "{}")
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not enforced on Windows")
    blocked.chmod(0o000)
    try:
        plan = plan_profile_inventory(config, data)
    finally:
        blocked.chmod(0o600)

    provider = _by_role(plan, "provider_registry")[0]
    assert provider.files == ()
    exclusion = _exclusion(plan, "provider_registry")
    assert exclusion.reason == "unreadable"
    assert exclusion.category == CATEGORY_UNRESOLVED


def test_walk_does_not_follow_nested_symlinked_directories(tmp_path):
    config, data = _profile(tmp_path)
    outside = tmp_path / "outside-tree"
    _write(outside / "hidden.py", "SECRET = 1\n")
    _write(config / "models" / "keep.json", "{}")
    (config / "models" / "linked").symlink_to(outside, target_is_directory=True)

    plan = plan_profile_inventory(config, data)

    model = _by_role(plan, "model_metadata")[0]
    assert [item.path for item in model.files] == ["config/models/keep.json"]
    assert any(
        exclusion.reason == REASON_SYMLINK and exclusion.category == CATEGORY_UNRESOLVED
        for exclusion in plan.exclusions
    )


def test_registry_contract_matches_skill_cli_filename():
    from quantide.service.skill_cli import REGISTRY_FILE_NAME

    assert CONFIG_REGISTRATIONS == {
        REGISTRY_FILE_NAME: ("skill_targets", REASON_LOCAL_TARGET_REGISTRY)
    }


def test_skill_target_registry_is_excluded_as_an_opaque_file(tmp_path):
    config, data = _profile(tmp_path)
    agent_root = (tmp_path / "agent-root").resolve()
    agent_root.mkdir()
    _write(
        config / "skill-targets.json",
        json.dumps({"schema_version": "1.0", "targets": [str(agent_root)]}),
    )

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "skill_targets")
    assert (
        exclusion.relative_path,
        exclusion.reason,
        exclusion.category,
    ) == ("config/skill-targets.json", REASON_LOCAL_TARGET_REGISTRY, CATEGORY_EXCLUDED)
    assert plan.coverage_complete is True
    assert all("skill-targets.json" not in item.relative_path for item in plan.items)
    assert str(agent_root) not in json.dumps(plan.summary(), ensure_ascii=False)


def test_skill_target_registry_is_not_read(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not enforced on Windows")
    config, data = _profile(tmp_path)
    registry = _write(config / "skill-targets.json", '{"targets": ["/secret/agent"]}')
    registry.chmod(0o000)
    try:
        plan = plan_profile_inventory(config, data)
    finally:
        registry.chmod(0o600)

    exclusion = _exclusion(plan, "skill_targets")
    assert exclusion.category == CATEGORY_EXCLUDED


def test_missing_skill_target_registry_is_normal(tmp_path):
    config, data = _profile(tmp_path)
    plan = plan_profile_inventory(config, data)

    assert not _has_role(plan, "skill_targets")
    assert plan.coverage_complete is True


def test_same_named_skill_target_directory_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    (config / "skill-targets.json").mkdir()

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "skill_targets")
    assert exclusion.reason == REASON_NOT_REGULAR_FILE
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_same_named_skill_target_symlink_is_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    outside = _write(tmp_path / "outside-registry.json", "{}")
    (config / "skill-targets.json").symlink_to(outside)

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "skill_targets")
    assert exclusion.reason == REASON_SYMLINK
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_same_named_skill_target_special_file_is_unresolved(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation is not available")
    config, data = _profile(tmp_path)
    os.mkfifo(config / "skill-targets.json")

    plan = plan_profile_inventory(config, data)

    exclusion = _exclusion(plan, "skill_targets")
    assert exclusion.reason == REASON_NOT_REGULAR_FILE
    assert exclusion.category == CATEGORY_UNRESOLVED
    assert plan.coverage_complete is False


def test_similarly_named_suffix_is_still_unresolved(tmp_path):
    config, data = _profile(tmp_path)
    _write(config / "skill-targets.json.bak", "{}")
    _write(config / "my-skill-targets.json", "{}")

    plan = plan_profile_inventory(config, data)

    assert not _has_role(plan, "skill_targets")
    assert plan.coverage_complete is False
    assert any(
        exclusion.category == CATEGORY_UNRESOLVED
        and exclusion.relative_path
        in {
            "config/skill-targets.json.bak",
            "config/my-skill-targets.json",
        }
        for exclusion in plan.exclusions
    )


def test_external_skill_targets_file_is_not_excluded(tmp_path):
    config, data = _profile(tmp_path)
    external = (tmp_path / "external-factors").resolve()
    _write(external / "skill-targets.json", '{"targets": ["/elsewhere"]}')
    _set_directories(config, str(external), "")

    plan = plan_profile_inventory(config, data)

    factor = _by_role(plan, "user_factors")[0]
    assert "user-files/factors/skill-targets.json" in {item.path for item in factor.files}
    assert plan.coverage_complete is True
    assert not _has_role(plan, "skill_targets")
