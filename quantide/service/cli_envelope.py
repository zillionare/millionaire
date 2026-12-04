"""Stable JSON envelope shared by every ``millionaire --json`` command.

This module stays deliberately free of application/runtime imports so read-only
commands can emit the same envelope without loading the research or Web runtime.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any, cast


def json_safe(value: Any) -> Any:
    """Convert runtime values into strict JSON without NaN or Infinity."""
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def envelope(
    command: str,
    *,
    ok: bool,
    status: str,
    exit_code: int,
    data: Any = None,
    fingerprints: dict[str, Any] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the stable JSON envelope shared by every CLI subcommand."""
    payload = {
        "schema_version": "1.0",
        "command": command,
        "ok": ok,
        "status": status,
        "exit_code": exit_code,
        "fingerprints": fingerprints or {},
        "data": data if data is not None else {},
        "diagnostics": diagnostics or [],
    }
    return cast(dict[str, Any], json_safe(payload))


def envelope_json(payload: dict[str, Any], *, ensure_ascii: bool = False) -> str:
    return json.dumps(payload, ensure_ascii=ensure_ascii, indent=2, allow_nan=False)


__all__ = ["envelope", "envelope_json", "json_safe"]
