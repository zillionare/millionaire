"""Rebuilding a verified backup into a controlled recovery target.

``recover_profile`` composes existing verified primitives: it re-verifies the
bundle, restores it into a brand-new target, then proves the result is a
``CURRENT`` profile at the expected old version whose business rows equal the
backup. Every refusal is a controlled :class:`RecoveryError`, never a silent
success or an overwrite.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations.backup_bundle import create_profile_bundle
from quantide.service.installer_recovery import RecoveryError, recover_profile

FIXTURE = Path(__file__).resolve().parents[4] / "tests" / "assets" / "upgrade" / "v06_v1_baseline"


def _profile(root: Path) -> Path:
    target = root / "profile"
    shutil.copytree(FIXTURE, target, ignore=shutil.ignore_patterns("expected.json"))
    return target


def _bundle(root: Path) -> Path:
    profile = _profile(root)
    bundle = root / "bundle"
    create_profile_bundle(profile, profile, bundle)
    return bundle


def _orders(database: Path) -> list[tuple]:
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT qtoid, asset, side, shares, tm, price FROM orders ORDER BY qtoid"
        ).fetchall()


def test_recover_profile_rebuilds_matching_v1_data(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    recovered = recover_profile(bundle, tmp_path / "recovery", 1)

    assert recovered.db_schema == 1
    database = recovered.config_home / "quantide.db"
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        assert connection.execute("pragma user_version").fetchone()[0] == 1
    assert recovered.orders
    assert _orders(database) == list(recovered.orders)


def test_recover_profile_refuses_existing_target(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    target = tmp_path / "recovery"
    target.mkdir()
    with pytest.raises(RecoveryError) as caught:
        recover_profile(bundle, target, 1)
    assert caught.value.stage == "target"


def test_recover_profile_refuses_tampered_bundle(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    manifest = bundle / "bundle_manifest.json"
    manifest.write_text(manifest.read_text(encoding="utf-8")[:-40], encoding="utf-8")
    with pytest.raises(RecoveryError) as caught:
        recover_profile(bundle, tmp_path / "recovery", 1)
    assert caught.value.stage == "bundle"


def test_recover_profile_refuses_wrong_expected_version(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    with pytest.raises(RecoveryError) as caught:
        recover_profile(bundle, tmp_path / "recovery", 2)
    assert caught.value.stage == "verify"


def test_recover_profile_handles_separate_roots(tmp_path: Path) -> None:
    """A separate config/data profile is rebuilt into distinct roots."""
    from quantide.migrations import initialize_v1_profile

    config = tmp_path / "config-home"
    data = tmp_path / "data-home"
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with closing(sqlite3.connect(config / "quantide.db")) as connection:
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            ("acct", "000001.SZ", 1, 50.0, "o1"),
        )
        connection.commit()
    bundle = tmp_path / "bundle"
    create_profile_bundle(config, data, bundle)

    recovered = recover_profile(bundle, tmp_path / "recovery", 1)

    assert recovered.config_home != recovered.data_home
    assert recovered.config_home.name == "config"
    assert recovered.data_home.name == "data"
    assert _orders(recovered.config_home / "quantide.db") == list(recovered.orders)
