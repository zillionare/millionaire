"""The plugin memory ceiling is persistent, bounded and environment-overridable."""

from __future__ import annotations

import pytest

from quantide.config.factor_plugin_budget import (
    DEFAULT_FACTOR_PLUGIN_MEMORY_MB,
    MAX_FACTOR_PLUGIN_MEMORY_MB,
    MIN_FACTOR_PLUGIN_MEMORY_MB,
    configure_factor_plugin_memory_mb,
    effective_factor_plugin_memory_mb,
    parse_factor_plugin_memory_mb,
    saved_factor_plugin_memory_mb,
)
from quantide.config.paths import set_app_config_dir_override
from quantide.factors.plugins import _plugin_budget


@pytest.fixture(autouse=True)
def _isolated_profile(tmp_path, monkeypatch):
    """Keep the JSON preference and the operator override out of this machine."""
    set_app_config_dir_override(tmp_path / "config-home")
    monkeypatch.delenv("QUANTIDE_FACTOR_PLUGIN_MEMORY_MB", raising=False)
    yield
    set_app_config_dir_override(None)


def test_default_budget_clears_the_observed_full_market_panel() -> None:
    """11.53M rows already needed 773046272 bytes, so 512 MiB cannot be the default."""
    assert saved_factor_plugin_memory_mb() == 4096
    assert DEFAULT_FACTOR_PLUGIN_MEMORY_MB * 1024 * 1024 > 773_046_272


@pytest.mark.parametrize("value", ["1024", 2048, 4096, 8192])
def test_parse_accepts_values_inside_the_safe_range(value) -> None:
    assert parse_factor_plugin_memory_mb(value) == int(value)


@pytest.mark.parametrize(
    "value",
    ["", None, "abc", 0, MIN_FACTOR_PLUGIN_MEMORY_MB - 1, MAX_FACTOR_PLUGIN_MEMORY_MB + 1, True],
)
def test_parse_rejects_values_outside_the_safe_range(value) -> None:
    with pytest.raises(ValueError):
        parse_factor_plugin_memory_mb(value)


def test_saving_the_setting_persists_without_a_database(tmp_path) -> None:
    """An existing install gets the new ceiling from a JSON file, not a rebuild."""
    assert configure_factor_plugin_memory_mb("6144") == 6144
    path = tmp_path / "config-home" / "factor-plugin-budget.json"
    assert path.read_text(encoding="utf-8").strip() == '{\n  "memory_mb": 6144\n}'
    assert saved_factor_plugin_memory_mb() == 6144
    assert _plugin_budget()[1] == 6144 * 1024 * 1024


def test_damaged_file_reads_as_default_and_an_explicit_save_repairs_it(
    tmp_path,
) -> None:
    path = tmp_path / "config-home" / "factor-plugin-budget.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert saved_factor_plugin_memory_mb() == DEFAULT_FACTOR_PLUGIN_MEMORY_MB
    configure_factor_plugin_memory_mb(2048)
    assert saved_factor_plugin_memory_mb() == 2048


def test_explicit_environment_value_wins_over_the_saved_setting(monkeypatch) -> None:
    configure_factor_plugin_memory_mb(6144)
    monkeypatch.setenv("QUANTIDE_FACTOR_PLUGIN_MEMORY_MB", "1024")

    assert effective_factor_plugin_memory_mb() == 1024
    assert _plugin_budget()[1] == 1024 * 1024 * 1024


def test_invalid_environment_value_is_ignored_instead_of_disabling_the_ceiling(
    monkeypatch,
) -> None:
    configure_factor_plugin_memory_mb(6144)
    monkeypatch.setenv("QUANTIDE_FACTOR_PLUGIN_MEMORY_MB", "8192MiB")

    assert effective_factor_plugin_memory_mb() == 6144
    assert _plugin_budget()[1] == 6144 * 1024 * 1024
