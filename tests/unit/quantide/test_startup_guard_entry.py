"""Startup guard decisions on a fresh / current / crossed profile (batch 3).

``inspect_startup_profile`` is the read-only guard the CLI and web entry call
before any business start. These cases drive it directly (no web tree, no OS
listener, no real service) to pin:

* fresh      -- an empty config home is a ``fresh`` MISSING candidate;
* current    -- an initialized same-directory profile is ``CURRENT`` with a
  resolved data home and unchanged bytes;
* crossed    -- a config paired with another profile's data manifest is refused
  (``StartupStorageError``) before any start, and its bytes are unchanged;
* held lock  -- a held initialization lock is reported ``LOCKED`` without waiting
  or creating anything.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from quantide.data.schema_guard import StorageState
from quantide.migrations import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    PROFILE_LOCK_NAME,
    initialize_v1_profile,
    inspect_startup_profile,
)
from quantide.migrations.startup import StartupStorageError


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(config: Path) -> dict[str, str]:
    return {
        "db": _sha(config / "quantide.db"),
        "config": _sha(config / CONFIG_MANIFEST_NAME),
        "data": _sha(config / DATA_MANIFEST_NAME),
    }


def test_fresh_config_home_is_fresh(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()

    profile = inspect_startup_profile(config, db_path=config / "quantide.db")

    assert profile.fresh is True
    assert profile.inspection is not None
    assert profile.inspection.state is StorageState.MISSING
    assert list(config.iterdir()) == []


def test_current_profile_resolves_and_is_byte_stable(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    initialize_v1_profile(config)
    before = _snapshot(config)

    profile = inspect_startup_profile(config, db_path=config / "quantide.db")

    assert profile.fresh is False
    assert profile.inspection is not None
    assert profile.inspection.state is StorageState.CURRENT
    assert profile.data_home == config
    assert _snapshot(config) == before


def test_cross_paired_profile_is_refused(tmp_path: Path) -> None:
    config_a = tmp_path / "config-a"
    config_b = tmp_path / "config-b"
    config_a.mkdir()
    config_b.mkdir()
    initialize_v1_profile(config_a)
    initialize_v1_profile(config_b)
    (config_a / DATA_MANIFEST_NAME).write_bytes((config_b / DATA_MANIFEST_NAME).read_bytes())
    before = _snapshot(config_a)

    with pytest.raises(StartupStorageError) as caught:
        inspect_startup_profile(config_a, db_path=config_a / "quantide.db")

    assert caught.value.state is not StorageState.CURRENT
    assert _snapshot(config_a) == before


def test_held_initialization_lock_is_reported_locked(tmp_path: Path) -> None:
    from filelock import FileLock

    config = tmp_path / "config"
    config.mkdir()
    lock = FileLock(str(config / PROFILE_LOCK_NAME))
    lock.acquire()
    try:
        with pytest.raises(StartupStorageError) as caught:
            inspect_startup_profile(config, db_path=config / "quantide.db")
        assert caught.value.state is StorageState.LOCKED
    finally:
        lock.release()
