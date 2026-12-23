from __future__ import annotations

import os
import sys
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.config.output_paths import temporary_runtime_dir as _temporary_runtime_dir

DEFAULT_DATA_HOME = str(Path.home() / ".millionaire")
_APP_CONFIG_NAME = "millionaire"
_LEGACY_APP_CONFIG_NAME = "quantide"
_APP_CONFIG_DIR_OVERRIDE: Path | None = None


def temporary_runtime_dir() -> Path:
    """Keep the historical paths-module hook for callers and tests."""
    return _temporary_runtime_dir()


def normalize_data_home(home: str | Path | None = None) -> str:
    """Normalize the configured market-data home path.

    Blank values use the environment, then the user's durable market directory.
    Explicit paths expand `~` and may never point into the source checkout.
    """
    text = (
        str(home or "").strip()
        or os.environ.get("QUANTIDE_DATA_HOME", "").strip()
        or str(Path.home() / ".millionaire")
    )
    return str(external_runtime_path(text))


def default_factor_dir() -> Path:
    """Return the durable default directory for user factor plugins."""
    return get_app_config_dir() / "factors"


def default_strategy_dir() -> Path:
    """Return the durable default directory for user strategies."""
    return get_app_config_dir() / "strategies"


def _normalize_workspace_dir(value: str | Path | None, name: str) -> str:
    text = str(value or "").strip()
    candidate = Path(text) if text else get_app_config_dir() / name
    return str(external_runtime_path(candidate))


def normalize_factor_dir(value: str | Path | None = None) -> str:
    """Normalize ``factor_dir``; blank values use the durable app-config default."""
    return _normalize_workspace_dir(value, "factors")


def normalize_strategy_dir(value: str | Path | None = None) -> str:
    """Normalize ``strategy_dir``; blank values use the durable app-config default."""
    return _normalize_workspace_dir(value, "strategies")


def set_app_config_dir_override(path: str | Path | None) -> Path | None:
    """Override the app config directory for the current process.

    This is primarily used by tests that need an isolated sqlite database,
    pid file, and other runtime state under a temporary directory.
    """
    global _APP_CONFIG_DIR_OVERRIDE
    previous = _APP_CONFIG_DIR_OVERRIDE
    if path is None or not str(path).strip():
        _APP_CONFIG_DIR_OVERRIDE = None
    else:
        _APP_CONFIG_DIR_OVERRIDE = external_runtime_path(path)
    return previous


def clear_app_config_dir_override() -> None:
    """Clear the process-level app config directory override."""
    global _APP_CONFIG_DIR_OVERRIDE
    _APP_CONFIG_DIR_OVERRIDE = None


def _select_user_config_dir(base: Path) -> Path:
    """Prefer the new brand directory, but keep an existing legacy profile."""
    primary = external_runtime_path(base / _APP_CONFIG_NAME)
    legacy = external_runtime_path(base / _LEGACY_APP_CONFIG_NAME)
    if not primary.is_dir() and legacy.is_dir():
        return legacy
    return primary


def get_app_config_dir() -> Path:
    """Return the per-user configuration directory for Millionaire."""
    if _APP_CONFIG_DIR_OVERRIDE is not None:
        return _APP_CONFIG_DIR_OVERRIDE

    configured = os.environ.get("QUANTIDE_CONFIG_HOME", "").strip()
    if configured:
        return external_runtime_path(configured)

    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA")
        if base:
            return _select_user_config_dir(Path(base))
        return _select_user_config_dir(Path.home() / "AppData" / "Roaming")

    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return _select_user_config_dir(Path(base))
    return _select_user_config_dir(Path.home() / ".config")


def ensure_app_config_dir() -> Path:
    """Create the Millionaire configuration directory if needed."""
    path = get_app_config_dir()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def get_app_db_path() -> Path:
    """Return the sqlite database path stored in the config directory."""
    return ensure_app_config_dir() / "quantide.db"


def get_pid_file_path() -> Path:
    """Return the single-instance PID file path."""
    return ensure_app_config_dir() / ".quantide.pid"


def get_strategy_runtime_state_path() -> Path:
    """Return the persisted strategy runtime state file path."""
    return ensure_app_config_dir() / "strategy_runtimes.json"


def get_model_store_dir() -> Path:
    """Return the directory used to persist the latest strategy model."""
    path = ensure_app_config_dir() / "models"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def get_backtest_log_dir() -> Path:
    """Return the directory used to store saved backtest log files."""
    path = ensure_app_config_dir() / "backtest_logs"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def get_backtest_log_path(portfolio_id: str) -> Path:
    """Return the deterministic JSONL path for a backtest portfolio log."""
    filename = f"{portfolio_id}.jsonl"
    return get_backtest_log_dir() / filename


__all__ = [
    "DEFAULT_DATA_HOME",
    "clear_app_config_dir_override",
    "default_factor_dir",
    "default_strategy_dir",
    "ensure_app_config_dir",
    "get_app_config_dir",
    "get_app_db_path",
    "get_backtest_log_dir",
    "get_backtest_log_path",
    "get_model_store_dir",
    "get_pid_file_path",
    "get_strategy_runtime_state_path",
    "normalize_data_home",
    "normalize_factor_dir",
    "normalize_strategy_dir",
    "set_app_config_dir_override",
]
