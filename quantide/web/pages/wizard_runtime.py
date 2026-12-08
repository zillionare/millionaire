"""Runtime helpers shared by the initialization wizard."""

from __future__ import annotations

from starlette.applications import Starlette


def bootstrap_runtime_for_initialized_app(app: Starlette, *, catch_up: bool = True) -> bool:
    """Bootstrap the effective runtime into the current app after init completes.

    Two independent decisions stay separate: whether this app still needs a
    runtime, and whether that runtime's long-lived services are running. When
    the runtime is already attached (the wizard page was reopened), services
    that failed to start earlier are retried instead of reporting success from
    a stale "runtime exists" early return; ``start_runtime_services`` skips the
    components that already started.

    Returns whether every runtime service is running, so a completion page can
    report a retryable failure instead of redirecting into a half-started app.
    """
    from quantide.app_factory import _attach_runtime_to_app_states
    from quantide.config.settings import get_data_home
    from quantide.core.runtime import RuntimeBootstrap
    from quantide.data import init_data
    from quantide.service.lifecycle import start_runtime_services
    from quantide.service.strategy_runtime import strategy_runtime_manager

    root_app = getattr(getattr(app, "state", None), "root_app", None) or app
    if getattr(root_app.state, "runtime", None) is None:
        init_data(get_data_home(), init_db=False)
        runtime = RuntimeBootstrap().bootstrap()
        strategy_runtime_manager.bootstrap_from_runtime(runtime)
        root_app.state.runtime = runtime
        root_app.state.strategy_runtime_manager = strategy_runtime_manager
        _attach_runtime_to_app_states(runtime)
    return start_runtime_services(root_app, catch_up=catch_up)


__all__ = ["bootstrap_runtime_for_initialized_app"]
