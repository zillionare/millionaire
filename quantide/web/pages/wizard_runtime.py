"""Runtime helpers shared by the initialization wizard."""

from __future__ import annotations

from starlette.applications import Starlette


def bootstrap_runtime_for_initialized_app(app: Starlette) -> None:
    """Bootstrap the effective runtime into the current app after init completes."""
    from quantide.app_factory import _attach_runtime_to_app_states
    from quantide.config.settings import get_data_home
    from quantide.core.runtime import RuntimeBootstrap
    from quantide.data import init_data
    from quantide.service.strategy_runtime import strategy_runtime_manager

    root_app = getattr(getattr(app, "state", None), "root_app", None) or app
    if getattr(root_app.state, "runtime", None) is not None:
        return

    init_data(get_data_home(), init_db=False)
    runtime = RuntimeBootstrap().bootstrap()
    strategy_runtime_manager.bootstrap_from_runtime(runtime)
    root_app.state.runtime = runtime
    root_app.state.strategy_runtime_manager = strategy_runtime_manager
    _attach_runtime_to_app_states(runtime)


__all__ = ["bootstrap_runtime_for_initialized_app"]
