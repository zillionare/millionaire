"""Run the data wind tunnel in an isolated, budgeted child process.

Provider code is user/AI supplied, so no long-lived or short-lived caller should
import it by default: a hang, a ``sys.exit()`` or a runaway allocation must not
take the CLI, the web service or the workbench down with it. The child rebuilds
the sample frames and the provider import from scratch and returns the report,
its metadata and any classified error as plain data. The parent only composes
verdicts and writes the registry.

Before importing the provider the child drops any environment variable that
names a sample location and switches to a scratch working directory, so a
provider that tries to read the answer key by path fails instead of quietly
succeeding (``AC-5213``). This is process isolation, not an OS-level sandbox.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.service.process_runner import (
    CANCELLED,
    FAILED,
    MEMORY,
    SUCCEEDED,
    TIMEOUT,
    run_isolated,
)

DEFAULT_TIMEOUT_SECONDS = 60.0
SMALL_INPUT_TIMEOUT_SECONDS = 5.0
DISCOVERY_TIMEOUT_SECONDS = 15.0
SYNC_TIMEOUT_SECONDS = 150.0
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


def _prepare_child(payload: dict[str, Any]) -> None:
    """Scrub sample env, bind the caller's profile, then isolate the cwd.

    The spawned child does not inherit the parent's in-process config-directory
    override, so it is passed explicitly; without it a web discovery would scan
    the developer's real profile instead of the active one.
    """
    from quantide.config.paths import set_app_config_dir_override

    scrub_environment()
    config_home = str(payload.get("config_home") or "").strip()
    if config_home:
        set_app_config_dir_override(config_home)


def _child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import the provider and run the wind tunnel, returning plain data.

    The report, the provider metadata needed to re-fingerprint in the parent,
    and any classified refusal all cross the boundary as data. No provider
    object, callable or module ever does.
    """
    from quantide.data.datasets.discovery import provider_metadata
    from quantide.data.datasets.errors import ProviderError
    from quantide.service.provider_service import _check_in_process

    _prepare_child(payload)
    with tempfile.TemporaryDirectory(prefix="quantide-provider-cwd-") as scratch:
        os.chdir(scratch)
        try:
            outcome, provider = _check_in_process(
                payload["provider"], directory=payload.get("directory")
            )
        except ProviderError as exc:
            return {"status": "error", "code": exc.code.value, "message": str(exc)}
        except (ValueError, OSError) as exc:
            return {"status": "error", "code": "invalid_request", "message": str(exc)}
        # Any other exception is the provider crashing.  It must not become a
        # traceback in the parent, so it is re-raised as a classified refusal:
        # ``process_runner`` turns an escaping exception into a structured
        # failure that ``_finish`` reports as ``failed``, never as PASS.
        return {
            "status": "report",
            "report": outcome.report.as_dict(),
            "metadata": provider_metadata(provider).as_dict(),
        }


def _discovery_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import every provider file in the child and return executable-free metadata."""
    from quantide.data.datasets.discovery import (
        ProviderMetadataDiscovery,
        discover_providers,
    )

    _prepare_child(payload)
    with tempfile.TemporaryDirectory(prefix="quantide-provider-cwd-") as scratch:
        os.chdir(scratch)
        discovery = discover_providers(payload["directory"])
        return ProviderMetadataDiscovery.from_discovery(discovery).as_dict()


def _bind_data_home(value: Any) -> str:
    """Point the child at the caller's resolved data home before user code runs."""
    text = str(value or "").strip()
    if text:
        os.environ["QUANTIDE_DATA_HOME"] = text
    return text


def _sync_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Import the provider, run the gated sync and return a plain plan.

    The child performs the registration, current-fingerprint and enable-key
    checks and does the actual reads/writes. The parent receives only the
    serialised ``SyncPlan`` or a classified refusal; no provider object,
    callable or module crosses the boundary.
    """
    from quantide.data.datasets.registry import ProviderRegistryError
    from quantide.service.provider_sync import SyncRefused, sync_provider

    _prepare_child(payload)
    data_home = _bind_data_home(payload.get("data_home"))
    with tempfile.TemporaryDirectory(prefix="quantide-provider-cwd-") as scratch:
        os.chdir(scratch)
        try:
            plan = sync_provider(
                payload["provider"],
                start=payload.get("start"),
                end=payload.get("end"),
                datasets=payload.get("datasets") or None,
                markets=payload.get("markets") or None,
                directory=payload.get("directory"),
                home=data_home or None,
            )
        except SyncRefused as exc:
            return {"status": "refused", "code": "sync_refused", "message": str(exc)}
        except ProviderRegistryError as exc:
            return {"status": "error", "code": "invalid_request", "message": str(exc)}
        except (ValueError, OSError) as exc:
            return {"status": "error", "code": "invalid_request", "message": str(exc)}
        # Anything else is the sync crashing mid-way.  It escapes to
        # ``process_runner``, which reports a structured ``failed`` outcome the
        # CLI maps to SYNC_FAILED; it can never be mistaken for a plan or PASS.
        return {"status": "plan", "plan": plan.as_dict()}


def _payload(provider: str | None, directory: str | Path | None) -> dict[str, Any]:
    from quantide.config.paths import get_app_config_dir

    return {
        "provider": provider,
        "directory": None if directory is None else str(Path(directory).expanduser().absolute()),
        "config_home": str(Path(get_app_config_dir()).expanduser().absolute()),
    }


def _finish(outcome: Any) -> IsolatedOutcome:
    """Convert a process outcome, keeping budget and cancellation distinct."""
    if outcome.status == SUCCEEDED and isinstance(outcome.value, dict):
        return IsolatedOutcome(SUCCEEDED, value=outcome.value)
    if outcome.status in {TIMEOUT, MEMORY, CANCELLED}:
        return IsolatedOutcome(outcome.status, error=str(outcome.error or ""))
    return IsolatedOutcome(FAILED, error=str(outcome.error or outcome.status))


def run_provider_check(
    provider: str,
    *,
    directory: str | Path | None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Run one provider's wind tunnel in a child process."""
    return _finish(
        run_isolated(
            _child,
            _payload(provider, directory),
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
        )
    )


def run_provider_discovery(
    directory: str | Path,
    *,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Discover provider declarations in a child process.

    The parent receives plain metadata only; a hanging or crashing provider
    cannot execute in the web process or take the page down with it.
    """
    return _finish(
        run_isolated(
            _discovery_child,
            _payload(None, directory),
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
        )
    )


def run_provider_sync(
    provider: str,
    *,
    directory: str | Path | None,
    data_home: str | Path | None,
    start: str | None = None,
    end: str | None = None,
    datasets: list[str] | None = None,
    markets: list[str] | None = None,
    timeout: float = SYNC_TIMEOUT_SECONDS,
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES,
    cancel: Any = None,
) -> IsolatedOutcome:
    """Run one gated provider sync in a controlled child process.

    The parent never imports the provider or reads its data. It passes the
    resolved config/data homes plus the already-supported filters, and receives
    either a serialised ``SyncPlan`` or a classified refusal. The child checks
    registration, the current fingerprint and the enable keys before writing,
    so a failed child cannot report a false success.
    """
    payload = {
        **_payload(provider, directory),
        "data_home": None if data_home is None else str(data_home),
        "start": start,
        "end": end,
        "datasets": list(datasets or []),
        "markets": list(markets or []),
    }
    return _finish(
        run_isolated(
            _sync_child,
            payload,
            timeout=timeout,
            memory_bytes=memory_bytes,
            cancel=cancel,
        )
    )


__all__ = [
    "DEFAULT_MEMORY_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DISCOVERY_TIMEOUT_SECONDS",
    "IsolatedOutcome",
    "SMALL_INPUT_TIMEOUT_SECONDS",
    "SYNC_TIMEOUT_SECONDS",
    "run_provider_check",
    "run_provider_discovery",
    "run_provider_sync",
    "scrub_environment",
]
