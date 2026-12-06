"""The served application warms only third-party imports after startup."""

from __future__ import annotations

import threading

import pytest

from tests.e2e.support.init_wizard_session import init_wizard_e2e_session


@pytest.mark.e2e
@pytest.mark.release_gate
def test_startup_imports_safe_dependencies_without_populating_strategy_cache() -> None:
    from quantide.service import discovery

    with init_wizard_e2e_session(warm_cache=True) as session:
        done = getattr(session.client.app.state, "warmup_done", None)
        assert isinstance(done, threading.Event)
        assert done.wait(timeout=60)

        assert discovery.strategy_loader.list_strategies() == []


@pytest.mark.e2e
def test_embedded_apps_skip_warmup_unless_requested() -> None:
    with init_wizard_e2e_session() as session:
        assert getattr(session.client.app.state, "warmup_done", None) is None
