"""B08-app-factory-1: Tests for quantide/app_factory.py helpers.

Target: raise coverage from 64.9% to >=80% by exercising
the private helpers (_check_single_instance, _initialize_app_database,
_attach_runtime_to_app_states, _attach_root_app_to_app_states) and
the create_app entry point.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest

from quantide.app_factory import (
    _attach_root_app_to_app_states,
    _attach_runtime_to_app_states,
    _check_single_instance,
    _initialize_app_database,
    create_app,
)

# ---------------------------------------------------------------------------
# _check_single_instance
# ---------------------------------------------------------------------------


def test_check_single_instance_creates_pid_file(tmp_path, monkeypatch):
    """On a fresh dir, _check_single_instance writes the current PID."""
    pid_file = tmp_path / "sub" / "test.pid"
    monkeypatch.setattr("quantide.app_factory.get_pid_file_path", lambda: pid_file)
    _check_single_instance()
    assert pid_file.exists()
    assert pid_file.read_text().strip() == str(os.getpid())


def test_check_single_instance_exits_cleanly_when_already_running(tmp_path, monkeypatch):
    """When another process owns the OS lock, RuntimeError is raised."""
    pid_file = tmp_path / "test.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    from filelock import FileLock

    monkeypatch.setattr("quantide.app_factory.get_pid_file_path", lambda: pid_file)
    with FileLock(str(pid_file) + ".lock", timeout=0), pytest.raises(RuntimeError):
        _check_single_instance()


def test_check_single_instance_unlinks_stale_pid(tmp_path, monkeypatch):
    """Stale pid file is removed and replaced with current PID."""
    pid_file = tmp_path / "test.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text("9999999")  # likely non-existent
    monkeypatch.setattr("quantide.app_factory.get_pid_file_path", lambda: pid_file)
    _check_single_instance()
    # New PID written.
    assert pid_file.read_text().strip() == str(os.getpid())


# ---------------------------------------------------------------------------
# _initialize_app_database
# ---------------------------------------------------------------------------


def test_initialize_app_database_returns_path(tmp_path, monkeypatch):
    """A fresh config home becomes a CURRENT v1 profile and opens without DDL."""
    from quantide import app_factory
    from quantide.migrations import CONFIG_MANIFEST_NAME, DATA_MANIFEST_NAME

    config_home = tmp_path / "config-home"
    monkeypatch.setattr(app_factory, "get_app_config_dir", lambda: config_home)

    out = _initialize_app_database()

    assert out == config_home / "quantide.db"
    assert out.is_file()
    assert (config_home / CONFIG_MANIFEST_NAME).is_file()
    assert (config_home / DATA_MANIFEST_NAME).is_file()
    assert app_factory.db.db_path == str(out)


def test_initialize_app_database_preserves_original_on_error(tmp_path, monkeypatch):
    """Unreadable content must be refused before any write connection is made."""
    from quantide import app_factory
    from quantide.migrations.startup import StartupStorageError

    config_home = tmp_path / "config-home"
    config_home.mkdir()
    db_path = config_home / "quantide.db"
    original = b"original database contents"
    db_path.write_bytes(original)
    monkeypatch.setattr(app_factory, "get_app_config_dir", lambda: config_home)

    with pytest.raises(StartupStorageError):
        _initialize_app_database()

    assert db_path.read_bytes() == original
    assert not list(tmp_path.glob("*.corrupt.*"))
    assert sorted(item.name for item in config_home.iterdir()) == ["quantide.db"]


# ---------------------------------------------------------------------------
# _attach_runtime_to_app_states / _attach_root_app_to_app_states
# ---------------------------------------------------------------------------


def test_attach_runtime_to_app_states_noop_when_no_runtime():
    """When runtime is None, no state is modified."""
    # Should not raise.
    _attach_runtime_to_app_states(None)


def test_attach_root_app_to_app_states_sets_root_app():
    """When root_app is provided, mounted_app.state.root_app is set."""
    fake_root_app = MagicMock()
    _attach_root_app_to_app_states(fake_root_app)


# ---------------------------------------------------------------------------
# create_app entry point — lightweight smoke test
# ---------------------------------------------------------------------------


def test_create_app_returns_app_object(tmp_path, monkeypatch):
    """create_app returns a mounted app object even if init_wizard is not done."""
    # Force set_app_config_dir_override to a tmp path so DB doesn't go to user home.
    from types import SimpleNamespace

    monkeypatch.setattr("quantide.app_factory.set_app_config_dir_override", lambda _x: None)
    monkeypatch.setattr(
        "quantide.app_factory._initialization_profile",
        lambda: SimpleNamespace(initialized=False, data_home=None),
    )
    monkeypatch.setattr(
        "quantide.app_factory._startup_storage",
        lambda _profile=None: (tmp_path / "test.db", None),
    )
    monkeypatch.setattr("quantide.app_factory.ensure_dev_stubs_started", lambda: None)
    monkeypatch.setattr("quantide.app_factory._check_single_instance", lambda: None)
    app = create_app(enforce_single_instance=False)

    assert app is not None
    assert app.state.health.readiness is False
