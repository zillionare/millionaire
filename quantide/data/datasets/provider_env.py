"""Credential plumbing shared by provider child processes.

A provider declares only environment variable *names*.  Values come from the
user's saved settings, travel by value in the child payload, and are never
logged or persisted.  Missing values stay absent so the wind tunnel reports a
configuration blocker before any upstream request.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Any


def missing_environment(requirements: Iterable[str]) -> tuple[str, ...]:
    """Return declared names that have no non-empty value in this process."""
    return tuple(name for name in requirements if not str(os.environ.get(name) or "").strip())


def missing_environment_error(provider: Any, metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Build the child's missing-env refusal when a declared name has no value."""
    missing = missing_environment(getattr(provider, "env_requirements", ()) or ())
    if not missing:
        return None
    return {
        "status": "error",
        "code": "missing_env",
        "provider_id": getattr(provider, "provider_id", ""),
        "metadata": metadata,
        "message": "缺少环境变量 " + "、".join(missing),
    }


def apply_environment(values: Mapping[str, Any] | None) -> None:
    """Apply payload credentials without replacing an explicit environment."""
    for name, value in (values or {}).items():
        if isinstance(name, str) and isinstance(value, str) and value:
            os.environ.setdefault(name, value)


__all__ = ["apply_environment", "missing_environment", "missing_environment_error"]
