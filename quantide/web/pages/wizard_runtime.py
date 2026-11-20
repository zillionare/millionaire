"""Runtime helpers shared by the initialization wizard and dev-stub flows."""

from __future__ import annotations

from starlette.applications import Starlette

from quantide.config.paths import normalize_data_home
from quantide.data.models.app_state import AppState
from quantide.data.models.calendar import calendar
from quantide.data.models.daily_bars import daily_bars
from quantide.data.models.stocks import stock_list


def prepare_dev_stub_sample_data(state: AppState) -> None:
    """Import local fixture-backed sample data for dev-stub initialization."""
    from quantide.data import init_data

    home = normalize_data_home(getattr(state, "app_home", ""))
    init_data(home, init_db=True)

    calendar.update()
    stock_list.update()

    sync_end = calendar.last_trade_date()
    sync_start = getattr(state, "epoch", None) or sync_end
    if sync_start > sync_end:
        sync_start = sync_end
    daily_bars.fetch_with_daily_progress(sync_start, sync_end)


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


__all__ = ["bootstrap_runtime_for_initialized_app", "prepare_dev_stub_sample_data"]
