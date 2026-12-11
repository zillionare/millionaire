"""Reject a successful installer exit until the installed service is healthy.

Installation acceptance is version-aware: the response must report the real
boolean ``readiness``, ``migration.state=CURRENT`` with no pending steps, and
the app/db/config/data versions defined by the artifact that was just
installed. A reachable port or ``status=ok`` alone is not success. Only fixed
reason codes are printed, never values copied from the response.
"""

from __future__ import annotations

import argparse
import urllib.request

#: A first launch imports the full application, opens SQLite and binds the
#: port; a cold, loaded machine can take well over the old 45 seconds. The
#: budget is generous because a slow success must not be reported as failure.
DEFAULT_TIMEOUT = 120.0


def _default_timeout() -> float:
    """Allow an installer to raise the readiness budget without code changes."""
    import os

    raw = os.environ.get("MILLIONAIRE_INSTALL_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        return max(1.0, float(raw))
    except ValueError:
        return DEFAULT_TIMEOUT


def main(argv: list[str] | None = None) -> int:
    """Wait for the installed service to satisfy the strict health contract."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--strict",
        action="store_true",
        help="Explicitly require the v0.6 version-aware contract (the default).",
    )
    mode.add_argument(
        "--legacy-status-only",
        action="store_true",
        help="Non-install compatibility mode: accept status=ok only. "
        "Never use this for v0.6 installation acceptance.",
    )
    parser.add_argument("--timeout", type=float, default=_default_timeout())
    parser.add_argument("--interval", type=float, default=0.2)
    args = parser.parse_args(argv)

    from quantide.config.server_address import local_url
    from quantide.service.health_acceptance import (
        HealthAcceptanceError,
        HealthExpectation,
        wait_for_health,
    )

    url = local_url() + "/api/health"
    if args.legacy_status_only:
        return _legacy_wait(url, timeout=args.timeout, interval=args.interval)
    # --strict is the default contract; install.sh passes it explicitly so an
    # accidental fallback to status-only acceptance is visible in the call site.
    try:
        wait_for_health(
            url,
            HealthExpectation.from_current(),
            timeout=args.timeout,
            interval=args.interval,
        )
    except HealthAcceptanceError as error:
        raise RuntimeError(str(error)) from None
    return 0


def _legacy_wait(url: str, *, timeout: float, interval: float) -> int:
    """Preserve the old port-only contract for non-install consumers."""
    import json
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                payload = json.load(response)
            if payload.get("status") == "ok":
                return 0
        except (OSError, ValueError):
            pass
        time.sleep(interval)
    raise RuntimeError("Installed service did not become healthy")


if __name__ == "__main__":
    raise SystemExit(main())
