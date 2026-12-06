"""Unsafe onboarding data-home targets: refuse without creating or rewriting."""

from __future__ import annotations

from pathlib import Path

import pytest

from quantide.migrations import (
    DATA_MANIFEST_NAME,
    initialize_v1_profile,
    pair_new_data_home,
    preflight_data_home,
)
from quantide.migrations.pairing import DataPairingError

ROOT = Path(__file__).resolve().parents[4]


def _config_profile(root: Path) -> Path:
    config_home = root / "config-home"
    config_home.mkdir(parents=True)
    initialize_v1_profile(config_home)
    return config_home


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(item.relative_to(directory)): item.read_bytes()
        for item in sorted(directory.rglob("*"))
        if item.is_file()
    }


def test_symlink_target_is_refused_without_touching_the_alias(tmp_path):
    config_home = _config_profile(tmp_path)
    real = tmp_path / "real-market"
    real.mkdir()
    alias = tmp_path / "market-alias"
    alias.symlink_to(real)
    before = _snapshot(real)

    with pytest.raises(DataPairingError, match="符号链接"):
        preflight_data_home(config_home, alias)
    with pytest.raises(DataPairingError, match="符号链接"):
        pair_new_data_home(config_home, alias)

    assert _snapshot(real) == before
    assert not (real / DATA_MANIFEST_NAME).exists()


def test_data_home_inside_config_home_is_refused(tmp_path):
    config_home = _config_profile(tmp_path)
    nested = config_home / "market"
    nested.mkdir()

    with pytest.raises(DataPairingError, match="嵌套"):
        preflight_data_home(config_home, nested)
    with pytest.raises(DataPairingError, match="嵌套"):
        pair_new_data_home(config_home, nested)

    assert not (nested / DATA_MANIFEST_NAME).exists()


def test_config_home_inside_data_home_is_refused(tmp_path):
    outer = tmp_path / "outer-market"
    config_home = outer / "config-home"
    config_home.mkdir(parents=True)
    initialize_v1_profile(config_home)

    with pytest.raises(DataPairingError, match="嵌套"):
        preflight_data_home(config_home, outer)
    with pytest.raises(DataPairingError, match="嵌套"):
        pair_new_data_home(config_home, outer)


def test_source_checkout_target_is_refused(tmp_path):
    config_home = _config_profile(tmp_path)

    with pytest.raises(DataPairingError, match="源码树之外"):
        preflight_data_home(config_home, ROOT / "data")
    with pytest.raises(DataPairingError, match="源码树之外"):
        pair_new_data_home(config_home, ROOT / "data")


def test_same_directory_profile_without_data_manifest_is_never_backfilled(tmp_path):
    config_home = tmp_path / "same-home"
    config_home.mkdir()
    initialize_v1_profile(config_home)
    (config_home / DATA_MANIFEST_NAME).unlink()
    before = _snapshot(config_home)

    with pytest.raises(DataPairingError, match="同目录 profile 缺少数据清单"):
        pair_new_data_home(config_home, config_home)

    assert _snapshot(config_home) == before


def test_preflight_allows_retry_on_paired_directory_that_now_has_market_data(tmp_path):
    config_home = _config_profile(tmp_path)
    data_home = tmp_path / "external-market"
    data_home.mkdir()
    pair_new_data_home(config_home, data_home)
    seeded = data_home / "data" / "bars" / "daily" / "fixture.parquet"
    seeded.parent.mkdir(parents=True)
    seeded.write_bytes(b"market-bytes")

    preflight_data_home(config_home, data_home)

    assert pair_new_data_home(config_home, data_home).created is False
    assert seeded.read_bytes() == b"market-bytes"
