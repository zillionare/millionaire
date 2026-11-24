"""Run the data wind tunnel in an isolated, budgeted child process.

Provider code is user/AI supplied, so it must never run in the web or CLI
process: a hang, a ``sys.exit()`` or a runaway allocation would take the
service down.  The child rebuilds the sample frames and the provider import
from scratch and returns the report as plain data; the parent only composes
verdicts and writes the registry.

Before importing the provider the child drops any environment variable that
names a sample location and switches to a scratch working directory, so a
provider that tries to read the answer key by path fails instead of quietly
succeeding (``AC-5213``).
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.service.process_runner import FAILED, MEMORY, SUCCEEDED, TIMEOUT, run_isolated

DEFAULT_TIMEOUT_SECONDS = 60.0
SMALL_INPUT_TIMEOUT_SECONDS = 5.0
DEFAULT_MEMORY_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class IsolatedOutcome:
    """What the child returned, or why it could not finish."""

    status: str
    value: dict[str, Any] | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == SUCCEEDED and self.value is not None


def scrub_environment() -> None:
    """Drop sample-naming variables and leave the sample-path env unreadable."""
    for key in list(os.environ):
        if "SAMPLE" in key.upper():
            os.environ.pop(key, None)


def _child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import the provider and run the wind tunnel, returning plain data."""
    from quantide.service.provider_service import check_provider

    scrub_environment()
    with tempfile.TemporaryDirectory(prefix="quantide-provider-cwd-") as scratch:
        os.chdir(scratch)
        return check_provider(
            payload["provider_id"], directory=payload["directory"]
        ).report.as_dict()


def run_provider_check(
    provider_id: str,
    *,
    directory: str | Path,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Run one provider's wind tunnel in a child process."""
    outcome = run_isolated(
        _child,
        {"provider_id": provider_id, "directory": str(directory)},
        timeout=timeout,
        memory_bytes=memory_bytes,
        cancel=cancel,
    )
    if outcome.status == SUCCEEDED and isinstance(outcome.value, dict):
        return IsolatedOutcome(SUCCEEDED, value=outcome.value)
    if outcome.status in {TIMEOUT, MEMORY}:
        return IsolatedOutcome(outcome.status, error=str(outcome.error or ""))
    return IsolatedOutcome(FAILED, error=str(outcome.error or outcome.status))


__all__ = [
    "DEFAULT_MEMORY_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "IsolatedOutcome",
    "SMALL_INPUT_TIMEOUT_SECONDS",
    "run_provider_check",
    "scrub_environment",
]
