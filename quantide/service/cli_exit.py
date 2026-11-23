"""Shared exit-code semantics for every ``millionaire --json`` command."""

from __future__ import annotations

from quantide.data.datasets.wind_tunnel import Status

EXIT_OK = 0
EXIT_CONTRACT = 2
EXIT_FAIL = 3
EXIT_INSUFFICIENT = 4

#: Verdict -> exit code, identical for factor, data and strategy wind tunnels.
STATUS_EXIT: dict[Status, int] = {
    Status.PASS: EXIT_OK,
    Status.FAIL: EXIT_FAIL,
    Status.INCONCLUSIVE: EXIT_INSUFFICIENT,
    Status.STALE: EXIT_INSUFFICIENT,
    Status.UNVERIFIED: EXIT_INSUFFICIENT,
}
