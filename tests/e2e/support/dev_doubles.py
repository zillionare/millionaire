"""Explicit local development doubles for end-to-end tests.

This replaces the retired ``QUANTIDE_ENABLE_DEV_STUBS`` switch.  Tests that need
a deterministic gateway and market source opt in here, so nothing in production
reads an environment variable and no test depends on a hidden global switch.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from tests.e2e.support.gateway_stub import GatewayStub, running_gateway_stub
from tests.e2e.support.tushare_stub import patched_tushare_fetcher


@contextmanager
def running_dev_doubles(
    *,
    prefix: str = "/qmt",
    scenario: Mapping[str, Any] | None = None,
    api_key: str = "stub-api-key",
) -> Iterator[GatewayStub]:
    """Yield a running gateway stub with a fixture-backed Tushare fetcher.

    Both doubles are started explicitly and stopped on exit; the fixture fetcher
    is installed only for the duration of the ``with`` block.
    """
    with running_gateway_stub(prefix=prefix, scenario=scenario, api_key=api_key) as stub:
        with patched_tushare_fetcher():
            yield stub


__all__ = ["running_dev_doubles"]
