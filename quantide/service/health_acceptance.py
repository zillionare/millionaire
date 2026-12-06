"""Strict version-aware acceptance for installation health checks.

The installer must not treat "the port answers" as success. This module owns
one small, pure predicate shared by ``scripts/wait_for_service.py`` and
``scripts/verify_installer.py``: ``readiness`` must be the real boolean
``true``, ``migration.state`` must be ``CURRENT``, and the reported storage and
application versions must equal the values this program defines. Reasons are
fixed codes so logs never echo values taken from an untrusted response.
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

_OPENER = Callable[..., Any]


class HealthAcceptanceError(RuntimeError):
    """A health response does not prove a healthy, compatible service."""


@dataclass(frozen=True)
class HealthExpectation:
    """The versions an installer accepts for the artifact it just installed."""

    app_version: str
    db_schema: int
    config: int
    data_layout: int
    edition: str | None = None

    @classmethod
    def from_current(cls) -> HealthExpectation:
        """Build the expectation from this program's version definitions."""
        from quantide.config.branding import get_runtime_edition
        from quantide.storage_versions import get_version_info

        facts = get_version_info()
        return cls(
            app_version=facts.app_version,
            db_schema=facts.db_schema_version,
            config=facts.config_version,
            data_layout=facts.data_layout_version,
            edition=get_runtime_edition(),
        )


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _check_envelope(
    payload: Mapping[str, Any],
    expected: HealthExpectation,
    previous_pid: int | None,
) -> str | None:
    if payload.get("status") != "ok":
        return "status"
    if payload.get("readiness") is not True:
        return "readiness"
    pid = payload.get("pid")
    if type(pid) is not int or pid <= 0:
        return "pid"
    if previous_pid is not None and pid == previous_pid:
        return "pid.unchanged"
    edition = payload.get("edition")
    if not _is_text(edition):
        return "edition"
    if expected.edition is not None and edition != expected.edition:
        return "edition.mismatch"
    return None


def _check_migration(payload: Mapping[str, Any]) -> str | None:
    migration = payload.get("migration")
    if not isinstance(migration, Mapping):
        return "migration"
    if migration.get("state") != "CURRENT":
        return "migration.state"
    if migration.get("pending") != []:
        return "migration.pending"
    return None


def _check_versions(payload: Mapping[str, Any], expected: HealthExpectation) -> str | None:
    version = payload.get("version")
    if not isinstance(version, Mapping):
        return "version"
    if version.get("app") != expected.app_version:
        return "version.app"
    checks = (
        ("db_schema", expected.db_schema),
        ("config", expected.config),
        ("data_layout", expected.data_layout),
    )
    for key, wanted in checks:
        actual: Any = version.get(key)
        if type(actual) is not int or actual != wanted:
            return f"version.{key}"
    return None


def check_health(
    payload: object,
    expected: HealthExpectation,
    *,
    previous_pid: int | None = None,
) -> str | None:
    """Return ``None`` when ``payload`` is acceptable, else a fixed reason code.

    The payload is never echoed, formatted or logged here. Callers may safely
    surface the returned code.
    """
    if not isinstance(payload, Mapping):
        return "payload"
    for reason in (
        _check_envelope(payload, expected, previous_pid),
        _check_migration(payload),
        _check_versions(payload, expected),
    ):
        if reason is not None:
            return reason
    return None


def wait_for_health(
    url: str,
    expected: HealthExpectation,
    *,
    previous_pid: int | None = None,
    timeout: float = 45.0,
    interval: float = 0.2,
    opener: _OPENER = urllib.request.urlopen,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll ``url`` until the strict contract accepts one response.

    Only the fixed reason code is used in the terminal error, never a value
    copied from the response. The caller receives the original payload only
    after it has passed every check.
    """
    deadline = clock() + timeout
    reason: str = "unreachable"
    while clock() < deadline:
        try:
            with opener(url, timeout=1) as response:
                payload = json.load(response)
        except (OSError, ValueError):
            reason = "unreachable"
        else:
            failure = check_health(payload, expected, previous_pid=previous_pid)
            if failure is None:
                return dict(payload)
            reason = failure
        sleep(interval)
    raise HealthAcceptanceError(f"health acceptance failed: {reason}")


__all__ = [
    "HealthAcceptanceError",
    "HealthExpectation",
    "check_health",
    "wait_for_health",
]
