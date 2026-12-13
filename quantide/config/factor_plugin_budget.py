"""Persist the external factor-plugin memory ceiling beside the profile.

Factor plugins run in isolated children with a resident-memory ceiling.  The
value is operator preference rather than account data, so it lives in its own
atomically written JSON file (like ``realtime-source.json``) instead of an
``app_state`` column: an existing installation can change it without a schema
migration or a database rebuild.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from loguru import logger

from quantide.config.paths import ensure_app_config_dir, get_app_config_dir
from quantide.core.atomic_files import read_json_dict, write_json

#: A full-market daily panel of about 11.5M rows needs roughly 737 MiB before
#: the factor itself runs (observed 773046272 bytes), so 512 MiB aborted at
#: startup.  The ceiling is never preallocated.
DEFAULT_FACTOR_PLUGIN_MEMORY_MB = 4096
MIN_FACTOR_PLUGIN_MEMORY_MB = 256
MAX_FACTOR_PLUGIN_MEMORY_MB = 65536

_ENV_VAR = "QUANTIDE_FACTOR_PLUGIN_MEMORY_MB"
#: Public env-var name for callers that document or surface the override.
ENV_VAR = _ENV_VAR


def parse_factor_plugin_memory_mb(value: Any) -> int:
    """Validate a memory budget in MiB, rejecting booleans and out-of-range typos."""
    if isinstance(value, bool):
        raise ValueError(f"因子插件内存预算必须是整数 MiB，当前为 {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"因子插件内存预算必须是整数 MiB，当前为 {value!r}") from exc
    if not MIN_FACTOR_PLUGIN_MEMORY_MB <= parsed <= MAX_FACTOR_PLUGIN_MEMORY_MB:
        raise ValueError(
            f"因子插件内存预算必须在 {MIN_FACTOR_PLUGIN_MEMORY_MB}.."
            f"{MAX_FACTOR_PLUGIN_MEMORY_MB} MiB 之间，当前为 {parsed}"
        )
    return parsed


def _config_path(*, ensure: bool = False) -> Path:
    """Resolve the JSON preference; reads never create the config directory."""
    root = ensure_app_config_dir() if ensure else get_app_config_dir()
    return root / "factor-plugin-budget.json"


def saved_factor_plugin_memory_mb() -> int:
    """Return the persisted ceiling, falling back to the default when absent.

    A damaged or foreign file carries no usable choice and reads as the default,
    exactly like a missing file; the worker still receives a bounded child.
    """
    payload = read_json_dict(_config_path())
    value = payload.get("memory_mb")
    if value is None:
        return DEFAULT_FACTOR_PLUGIN_MEMORY_MB
    try:
        return parse_factor_plugin_memory_mb(value)
    except ValueError:
        return DEFAULT_FACTOR_PLUGIN_MEMORY_MB


def configure_factor_plugin_memory_mb(value: Any) -> int:
    """Validate and atomically save one ceiling; returns the stored MiB value."""
    memory_mb = parse_factor_plugin_memory_mb(value)
    path = _config_path(ensure=True)
    if path.is_file():
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # The durable writer refuses to replace unparseable files; a damaged
            # file has no setting worth keeping, so the explicit save repairs it.
            path.unlink()
    write_json(path, {"memory_mb": memory_mb})
    return memory_mb


def effective_factor_plugin_memory_mb() -> int:
    """Resolve the ceiling: service environment, then saved setting, then default.

    The environment variable remains the documented per-run escape hatch and
    stays authoritative.  An invalid environment value is ignored (the saved
    setting still bounds the child) rather than silently dropping the ceiling.
    """
    raw = os.environ.get(_ENV_VAR, "").strip()
    if raw:
        try:
            return parse_factor_plugin_memory_mb(raw)
        except ValueError:
            logger.warning("忽略非法的 {}={!r}", _ENV_VAR, raw)
    return saved_factor_plugin_memory_mb()


__all__ = [
    "DEFAULT_FACTOR_PLUGIN_MEMORY_MB",
    "ENV_VAR",
    "MAX_FACTOR_PLUGIN_MEMORY_MB",
    "MIN_FACTOR_PLUGIN_MEMORY_MB",
    "configure_factor_plugin_memory_mb",
    "effective_factor_plugin_memory_mb",
    "parse_factor_plugin_memory_mb",
    "saved_factor_plugin_memory_mb",
]
