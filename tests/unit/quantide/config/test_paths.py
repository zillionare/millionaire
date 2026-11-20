from pathlib import Path

import quantide.config.paths as paths_module


def test_get_app_config_dir_uses_xdg_home(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.setattr(paths_module.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))

    assert paths_module.get_app_config_dir() == tmp_path / "xdg-config" / "millionaire"


def test_get_app_config_dir_uses_appdata_on_windows(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.setattr(paths_module.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))

    assert paths_module.get_app_config_dir() == (
        tmp_path / "AppData" / "Roaming" / "millionaire"
    )


def test_get_app_config_dir_keeps_existing_legacy_profile(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.setattr(paths_module.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    legacy = tmp_path / "xdg-config" / "quantide"
    legacy.mkdir(parents=True)

    assert paths_module.get_app_config_dir() == legacy


def test_get_app_config_dir_prefers_new_profile_when_both_exist(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.setattr(paths_module.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    (tmp_path / "xdg-config" / "quantide").mkdir(parents=True)
    new = tmp_path / "xdg-config" / "millionaire"
    new.mkdir(parents=True)

    assert paths_module.get_app_config_dir() == new


def test_get_app_config_dir_prefers_explicit_override(tmp_path: Path):
    paths_module.set_app_config_dir_override(tmp_path / "custom-config")

    try:
        assert paths_module.get_app_config_dir() == tmp_path / "custom-config"
    finally:
        paths_module.clear_app_config_dir_override()


def test_normalize_data_home_expands_user_and_defaults_blank(monkeypatch):
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)
    from quantide.config.output_paths import temporary_runtime_dir
    assert paths_module.normalize_data_home("") == str(temporary_runtime_dir() / "market")
    assert paths_module.normalize_data_home("~/market-data") == str(Path("~/market-data").expanduser())


def test_get_backtest_log_path_uses_config_dir_override(tmp_path: Path):
    paths_module.set_app_config_dir_override(tmp_path / "custom-config")

    try:
        assert paths_module.get_backtest_log_dir() == tmp_path / "custom-config" / "backtest_logs"
        assert paths_module.get_backtest_log_path("demo-pf") == (
            tmp_path / "custom-config" / "backtest_logs" / "demo-pf.jsonl"
        )
    finally:
        paths_module.clear_app_config_dir_override()
