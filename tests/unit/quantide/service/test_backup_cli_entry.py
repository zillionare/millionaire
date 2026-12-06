"""The explicit-output cold backup through the real ``python -m quantide.cli``.

These cases drive the *actual* argument parser and dispatch (not the payload
functions directly), with an isolated config/data home under pytest's temporary
directory. They prove the user-facing priority:

* ``millionaire backup --output PATH`` writes a candidate bundle containing the
  SQLite snapshot (including orders and app state), the paired config/data
  manifests and the config user facts (factors);
* the default scope excludes the session secret, rebuildable caches and locks;
* no ``--output`` refuses before reading the source and prints an actionable
  ``millionaire backup --output ...`` example;
* the published bundle re-verifies read-only after the source is gone.

Nothing is installed, no service manager is touched and no network is used.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]


def _env(config: Path, data: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("QUANTIDE_")}
    env["QUANTIDE_CONFIG_HOME"] = str(config)
    env["QUANTIDE_DATA_HOME"] = str(data)
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONUTF8"] = "1"
    return env


def _run_cli(
    args: list[str], *, config: Path, data: Path, cwd: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "quantide.cli", *args],
        capture_output=True,
        cwd=str(cwd),
        env=_env(config, data),
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _tree(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    snapshot: dict[str, str] = {}
    for item in sorted(root.rglob("*")):
        relative = item.relative_to(root).as_posix()
        if item.is_symlink():
            snapshot[relative] = "link:" + str(item.readlink())
        elif item.is_file():
            snapshot[relative] = hashlib.sha256(item.read_bytes()).hexdigest()
        else:
            snapshot[relative] = "dir"
    return snapshot


def _initialize(config: Path, data: Path, *, config_home_is_ready: bool = True) -> None:
    config.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    if not config_home_is_ready:
        return
    from quantide.migrations import initialize_v1_profile

    initialize_v1_profile(config, data_home=data)


def _seed_orders(config: Path) -> None:
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute("INSERT INTO app_state (id, runtime_mode) VALUES (1, 'paper')")
        connection.execute(
            "INSERT INTO orders (portfolio_id, asset, side, shares, qtoid) "
            "VALUES ('p1', 'AAPL', 'buy', 100, 'order-1')"
        )


def test_real_backup_output_saves_sqlite_config_and_orders_without_secrets(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    _initialize(config, data)
    _seed_orders(config)
    (config / ".session-key").write_text("TOP-SECRET-VALUE", encoding="utf-8")
    (config / "factors").mkdir(exist_ok=True)
    (config / "factors" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (config / "market-snapshots").mkdir(exist_ok=True)
    (config / "market-snapshots" / "cache.bin").write_bytes(b"rebuildable")
    before = _tree(config)
    output_parent = tmp_path / "out"
    output_parent.mkdir()
    target = output_parent / "bundle"
    cwd = tmp_path / "cwd"
    cwd.mkdir()

    completed = _run_cli(
        ["backup", "--output", str(target), "--json"],
        config=config,
        data=data,
        cwd=cwd,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["command"] == "backup"
    assert payload["status"] == "VERIFIED"
    assert payload["ok"] is True
    summary = payload["data"]
    assert summary["scope"] == "profile_bundle_candidate"
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["verified"] is True

    # The source is untouched, and nothing leaked into the working directory.
    assert _tree(config) == before
    assert list(cwd.iterdir()) == []
    assert "TOP-SECRET-VALUE" not in completed.stdout
    assert "TOP-SECRET-VALUE" not in json.dumps(payload)

    # The candidate contains the SQLite snapshot, both paired manifests and the
    # config user facts (factors); the session key and the cache are excluded.
    files = {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()}
    assert "profile_core/config/quantide.db" in files
    assert "profile_core/config/config_manifest.json" in files
    assert "profile_core/data_manifest.json" in files
    assert "user_files/config/factors/demo.py" in files
    assert not any(".session-key" in name for name in files)
    assert not any("market-snapshots" in name or "cache.bin" in name for name in files)

    # Orders and app state survive in the snapshot byte-for-byte as rows.
    with (
        closing(sqlite3.connect(target / "profile_core" / "config" / "quantide.db")) as connection,
        connection,
    ):
        orders = connection.execute(
            "SELECT portfolio_id, asset, side, shares, qtoid FROM orders"
        ).fetchall()
        app_state = connection.execute("SELECT id, runtime_mode FROM app_state").fetchall()
    assert orders == [("p1", "AAPL", "buy", 100.0, "order-1")]
    assert app_state == [(1, "paper")]

    # The published bundle re-verifies read-only after the source is removed.
    shutil.rmtree(config)
    shutil.rmtree(data)
    verified = _run_cli(
        ["backup", "verify", "--bundle", str(target), "--json"],
        config=config,
        data=data,
        cwd=cwd,
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert json.loads(verified.stdout)["data"]["verified"] is True


def test_real_backup_without_output_prints_the_usable_command_and_writes_nothing(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    _initialize(config, data)
    before = _tree(config)
    cwd = tmp_path / "cwd"
    cwd.mkdir()

    completed = _run_cli(["backup"], config=config, data=data, cwd=cwd)

    assert completed.returncode == 2
    assert "millionaire backup --output" in completed.stdout
    assert "MISSING_OUTPUT" in completed.stdout or "ERROR" in completed.stdout
    assert _tree(config) == before
    assert list(cwd.iterdir()) == []


def test_migration_required_next_step_names_the_real_backup_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MIGRATION_REQUIRED guidance must show ``backup --output PATH``."""
    from quantide.migrations.baseline import PRODUCTION_REGISTRY
    from quantide.migrations.registry import Migration, compute_checksum
    from quantide.service.upgrade_cli import migrate_check_payload

    config = tmp_path / "config"
    data = tmp_path / "data"
    _initialize(config, data)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))

    def apply(connection: sqlite3.Connection, context: object) -> None:
        del connection, context

    def verify(connection: sqlite3.Connection, context: object) -> None:
        del connection, context

    registry = PRODUCTION_REGISTRY.with_migration(
        Migration(
            version=2,
            name="test_only_add_marker",
            checksum=compute_checksum("test-only-v2"),
            apply=apply,
            verify=verify,
        )
    )
    payload, exit_code = migrate_check_payload(config_home=config, registry=registry)

    assert exit_code == 3
    message = payload["diagnostics"][0]["message"]
    assert "millionaire backup --output PATH" in message
    assert "millionaire migrate apply --backup-dir PATH" in message


def test_real_backup_activity_cli_reports_stopped_profile(tmp_path: Path) -> None:
    config = tmp_path / "config"
    data = tmp_path / "data"
    cwd = tmp_path / "cwd"
    _initialize(config, data)
    cwd.mkdir()

    completed = _run_cli(["backup", "activity", "--json"], config=config, data=data, cwd=cwd)

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["command"] == "backup.activity"
    assert payload["status"] == "STOPPED"
    assert payload["ok"] is True
    assert list(cwd.iterdir()) == []
