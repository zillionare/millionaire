"""Isolated worker entry points for external factor plugins."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

import polars as pl

from quantide.factors.plugins import (
    FactorPlugin,
    PluginContractError,
    SkippedFactorReason,
    _load_plugin,
    _PluginLoadError,
    compute_plugin,
)


def _plugin_payload(plugin: FactorPlugin) -> dict[str, Any]:
    payload = asdict(plugin)
    payload.pop("compute", None)
    return payload


def _load_verified(path: str, expected_source_hash: str) -> FactorPlugin:
    if path.startswith("builtin:"):
        from quantide.factors.minute_factors import MINUTE_FACTOR_PLUGINS

        name = path.removeprefix("builtin:")
        entry = next((p for p in MINUTE_FACTOR_PLUGINS if p.factor_id == name), None)
        if entry is None or not expected_source_hash:
            raise PluginContractError("unknown or unversioned built-in factor")
        plugin = entry
    else:
        plugin = _load_plugin(Path(path))
    if expected_source_hash and plugin.source_hash != expected_source_hash:
        raise PluginContractError("plugin source changed before computation")
    return plugin


def inspect_plugin(path: str, expected_source_hash: str = "") -> dict[str, Any]:
    """Import one file inside a worker and return picklable metadata or a problem."""
    try:
        plugin = _load_plugin(Path(path))
        if expected_source_hash and plugin.source_hash != expected_source_hash:
            raise _PluginLoadError(
                SkippedFactorReason.IMPORT_ERROR,
                "source changed while it was being inspected",
            )
        return {"plugin": _plugin_payload(plugin)}
    except _PluginLoadError as exc:
        return {"problem": {"reason": exc.reason.value, "detail": exc.detail}}
    except BaseException as exc:  # worker boundary: SystemExit must not kill the parent
        return {"problem": {"reason": "ImportError", "detail": f"{type(exc).__name__}: {exc}"}}


def compute_once(path: str, expected_source_hash: str, frame: pl.DataFrame) -> pl.DataFrame:
    """Load and compute one plugin inside a worker process."""
    return compute_plugin(frame, _load_verified(path, expected_source_hash))


def compute_streamed(
    path: str,
    expected_source_hash: str,
    payload_paths: list[str],
) -> pl.DataFrame:
    """Warm one plugin module while reading payloads one at a time from IPC.

    The warm invariants audit needs the module to see the full baseline before
    the perturbed frame, but keeping both pickled frames resident doubles the
    worker payload.  Reading them sequentially keeps only one frame and one
    output alive, so a full-market audit stays inside the default budget.
    """
    plugin = _load_verified(path, expected_source_hash)
    result: pl.DataFrame | None = None
    for payload_path in payload_paths:
        frame = pl.read_ipc(payload_path)
        result = compute_plugin(frame, plugin)
        del frame
    if result is None:
        raise PluginContractError("流式插件计算没有输入面板")
    return result


def payload_directory() -> Path:
    """Return the runtime temp directory used for streamed plugin payloads."""
    from quantide.config.output_paths import temporary_runtime_dir

    root = temporary_runtime_dir() / "plugin-payloads"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def spool_payloads(directory: str | Path, frames: list[pl.DataFrame]) -> list[str]:
    """Write projected payloads to IPC files so a worker can stream them."""
    base = Path(directory)
    paths: list[str] = []
    for index, frame in enumerate(frames):
        path = base / f"payload-{index}.ipc"
        frame.write_ipc(path)
        paths.append(str(path))
    return paths


__all__ = [
    "compute_once",
    "compute_streamed",
    "inspect_plugin",
    "payload_directory",
    "spool_payloads",
]
