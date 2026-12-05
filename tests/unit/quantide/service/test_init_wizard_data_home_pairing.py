"""Onboarding data-home pairing: real manifests, safe refusals, no cache drift."""

from __future__ import annotations

from pathlib import Path

import pytest

from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP
from quantide.data.models.app_state import AppState
from quantide.data.schema_guard import StorageState
from quantide.migrations import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    ManifestError,
    initialize_v1_profile,
)
from quantide.migrations.pairing import pair_new_data_home
from quantide.service import init_wizard as init_wizard_module
from quantide.service.init_wizard import InitWizardService


def _config_profile(root: Path) -> Path:
    config_home = root / "config-home"
    config_home.mkdir(parents=True)
    initialize_v1_profile(config_home)
    return config_home


def _manifest_id(path: Path) -> str:
    import json

    return str(json.loads(path.read_text(encoding="utf-8"))["profile_id"])


@pytest.fixture()
def service(monkeypatch, tmp_path, db):
    config_home = _config_profile(tmp_path)
    monkeypatch.setattr(
        init_wizard_module, "get_app_config_dir", lambda: config_home
    )
    monkeypatch.setattr(
        init_wizard_module,
        "get_app_db_path",
        lambda: config_home / "quantide.db",
    )
    monkeypatch.setattr(
        init_wizard_module.AuthManager,
        "get_instance",
        staticmethod(lambda: None),
    )
    instance = InitWizardService()
    instance.reset_state_cache()
    return instance, config_home


def test_first_save_pairs_external_data_manifest_and_persists(service, tmp_path):
    wizard, config_home = service
    data_home = tmp_path / "external-data"
    assert not data_home.exists()

    wizard.save_runtime_config(
        home=str(data_home),
        host="127.0.0.1",
        port=8130,
        prefix="/quantide",
    )

    manifest = data_home / DATA_MANIFEST_NAME
    assert manifest.is_file()
    assert _manifest_id(manifest) == _manifest_id(config_home / CONFIG_MANIFEST_NAME)
    state = wizard.get_state(force_refresh=True)
    assert Path(state.app_home).resolve() == data_home.resolve()


def test_same_safe_path_retry_does_not_rewrite_manifest(service, tmp_path):
    wizard, _config_home = service
    data_home = tmp_path / "external-data"
    wizard.save_runtime_config(str(data_home), "127.0.0.1", 8130, "/")
    manifest = data_home / DATA_MANIFEST_NAME
    before_bytes = manifest.read_bytes()
    before_stat = manifest.stat()

    wizard.save_runtime_config(str(data_home), "127.0.0.1", 8130, "/")

    assert manifest.read_bytes() == before_bytes
    assert manifest.stat().st_ino == before_stat.st_ino
    assert manifest.stat().st_mtime_ns == before_stat.st_mtime_ns


def test_old_market_directory_is_refused_without_touching_files(service, tmp_path):
    wizard, config_home = service
    old_home = tmp_path / "old-market"
    (old_home / "data").mkdir(parents=True)
    keep = old_home / "data" / "calendar.parquet"
    keep.write_bytes(b"old market data")
    old_state = AppState(app_home=str(config_home), init_step=2)
    wizard.save_state(old_state)

    with pytest.raises(ValueError, match="未知内容"):
        wizard.save_runtime_config(str(old_home), "127.0.0.1", 8130, "/")

    assert keep.read_bytes() == b"old market data"
    assert not (old_home / DATA_MANIFEST_NAME).exists()
    assert Path(wizard.get_state().app_home).resolve() == config_home.resolve()
    assert Path(wizard.get_state(force_refresh=True).app_home).resolve() == config_home.resolve()


def test_other_profile_data_root_is_refused_without_overwrite(service, tmp_path):
    wizard, config_home = service
    other = tmp_path / "other-profile"
    other_config = other / "config"
    other_data = other / "data"
    other_config.mkdir(parents=True)
    other_data.mkdir()
    initialize_v1_profile(other_config, data_home=other_data)
    other_manifest = other_data / DATA_MANIFEST_NAME
    before = other_manifest.read_bytes()
    wizard.save_state(AppState(app_home=str(config_home), init_step=2))

    with pytest.raises(ValueError, match="其他 profile"):
        wizard.save_runtime_config(str(other_data), "127.0.0.1", 8130, "/")

    assert other_manifest.read_bytes() == before
    assert Path(wizard.get_state(force_refresh=True).app_home).resolve() == config_home.resolve()


def test_manifest_publish_failure_leaves_old_home_and_target_files(service, tmp_path, monkeypatch):
    wizard, config_home = service
    data_home = tmp_path / "external-data"
    data_home.mkdir()
    wizard.save_state(AppState(app_home=str(config_home), init_step=2))

    def fail_publish(manifest_path, **_kwargs):
        # A concurrent writer's file must never be deleted by our failure path.
        concurrent = Path(manifest_path).parent / "concurrent.txt"
        concurrent.write_text("keep", encoding="utf-8")
        raise ManifestError(StorageState.UNKNOWN, "injected publish failure")

    monkeypatch.setattr("quantide.migrations.pairing.create_data_manifest", fail_publish)

    with pytest.raises(ValueError, match="injected publish failure"):
        wizard.save_runtime_config(str(data_home), "127.0.0.1", 8130, "/")

    assert (data_home / "concurrent.txt").read_text(encoding="utf-8") == "keep"
    assert not (data_home / DATA_MANIFEST_NAME).exists()
    assert Path(wizard.get_state().app_home).resolve() == config_home.resolve()
    assert Path(wizard.get_state(force_refresh=True).app_home).resolve() == config_home.resolve()


def test_completed_profile_root_change_is_refused_before_creation(service, tmp_path):
    wizard, old_home = service
    new_home = tmp_path / "unexpected-new-home"
    wizard.save_state(
        AppState(
            app_home=str(old_home),
            init_completed=True,
            init_step=WIZARD_FINAL_STEP,
        )
    )

    with pytest.raises(ValueError, match="不支持在设置页自动更换数据目录"):
        wizard.save_runtime_config(str(new_home), "127.0.0.1", 8130, "/")

    assert not new_home.exists()
    state = wizard.get_state(force_refresh=True)
    assert state.app_home == str(old_home)
    assert not (new_home / DATA_MANIFEST_NAME).exists()


def test_completed_profile_same_root_is_allowed_without_new_manifest(service, tmp_path):
    wizard, _config_home = service
    data_home = tmp_path / "paired-data"
    data_home.mkdir()
    pair_new_data_home(_config_home, data_home)
    manifest = data_home / DATA_MANIFEST_NAME
    before = manifest.read_bytes()
    wizard.save_state(
        AppState(
            app_home=str(data_home),
            init_completed=True,
            init_step=WIZARD_FINAL_STEP,
        )
    )

    wizard.save_runtime_config(str(data_home), "127.0.0.1", 8130, "/updated")

    assert manifest.read_bytes() == before
    state = wizard.get_state(force_refresh=True)
    assert state.app_home == str(data_home)
    assert state.app_prefix == "/updated"
