"""Helpers for authenticated system-settings end-to-end sessions."""

from __future__ import annotations

import datetime
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from starlette.testclient import TestClient

from quantide.app_factory import _attach_runtime_to_app_states, create_app
from quantide.config.paths import clear_app_config_dir_override
from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP
from quantide.core.runtime.modes import RuntimeBootstrap
from quantide.data.models.app_state import AppState
from quantide.service.init_wizard import init_wizard
from quantide.service.registry import BrokerRegistry
from quantide.service.strategy_runtime import strategy_runtime_manager
from quantide.web.auth.manager import AuthManager
from quantide.web.pages import init_wizard as init_wizard_page
from tests.e2e.support.auth_fixture import ensure_test_admin
from tests.e2e.support.market_seed import seed_market_data
from tests.e2e.support.sqlite_state import capture_sqlite_state, restore_sqlite_state

_SYNC_STATUS_TEMPLATE = {
    "is_running": False,
    "current_task": "",
    "progress": 0,
    "stage": "",
    "message": "",
    "completed": False,
    "error": None,
    "minute30_mode": "",
    "minute30_running": False,
    "minute30_done": False,
    "minute30_progress": 0,
    "minute30_message": "",
    "minute30_error": None,
}


def _reset_market_data_hub() -> None:
    from quantide.service.market_data_hub import market_data_hub

    # ``MarketDataHub`` is intentionally a production singleton, but each
    # e2e app session must get a fresh test view of its in-memory state.
    market_data_hub.stop()
    with market_data_hub._lock:
        market_data_hub._snapshots.clear()
        market_data_hub._limits.clear()
        market_data_hub._subscribed.clear()


def _reset_broker_registry() -> None:
    """Clear process-global broker registrations between isolated e2e apps."""
    registry = BrokerRegistry()
    registry._brokers.clear()
    registry._default = None


def _reset_global_state() -> None:
    init_wizard._state = None
    previous_auth = AuthManager.get_instance()
    if previous_auth is not None:
        previous_auth.close()
    AuthManager._instance = None
    init_wizard_page._sync_status = dict(_SYNC_STATUS_TEMPLATE)
    init_wizard_page._set_download_error(None)
    init_wizard_page._set_reconfigure_mode(False)
    jobs_module = sys.modules.get("quantide.web.pages.system.jobs")
    if jobs_module is not None:
        jobs_module._job_enabled_state.clear()
    _reset_broker_registry()
    _reset_market_data_hub()


@dataclass
class SystemSettingsE2ESession:
    """Runtime objects used by system-settings e2e tests."""

    client: TestClient
    market_home: Path
    app_config_dir: Path


def _login_as_admin(client: TestClient) -> None:
    response = client.post(
        "/auth/login",
        data={
            "username": "admin",
            "password": "admin123",
            "redirect_to": "/system/gateway/",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


@contextmanager
def offline_startup_maintenance():
    """Keep app startup from contacting a real datasource.

    The seeded app state carries a placeholder Tushare token, and the startup
    ``data_maintenance_startup`` job would otherwise call ``maintain_data`` and
    issue real network requests with it.  Patching the shared entry point also
    covers the scheduler path, so individual tests do not each need their own
    patch.
    """
    with patch(
        "quantide.service.maintenance.maintain_data",
        return_value="e2e startup maintenance disabled",
    ):
        yield


@contextmanager
def open_system_settings_client(app_config_dir: Path, market_home: Path | None = None):
    """Open an authenticated client against an existing app config dir."""
    if market_home is not None:
        # A first-install market root is an empty external directory. Pair it
        # with the config profile before seeding files, exactly like the real
        # onboarding save. Pairing after seeding would (correctly) refuse an
        # existing unpaired market directory.
        market_home.mkdir(parents=True, exist_ok=True)
    with offline_startup_maintenance():
        app = create_app(
            app_config_dir=app_config_dir,
            enforce_single_instance=False,
        )
        ensure_test_admin()
        if market_home is not None:
            from quantide.migrations.pairing import pair_new_data_home

            pair_new_data_home(app_config_dir, market_home)
            _seed_market_data(market_home)
            _seed_initialized_state(market_home)
            # The app was created before the seeded state existed, so its own
            # bootstrap skipped ``init_data``.  Bind the data layer to the
            # seeded market home explicitly; otherwise stores stay at /dev/null.
            from quantide.config.settings import get_data_home
            from quantide.data import init_data

            # ``_seed_market_data`` already wrote the calendar and stock list,
            # so never fetch: with the dev-stub switch on, ``stock_list.load``
            # would otherwise call the real Tushare fetcher (dev stubs force a
            # refresh) and trip the offline socket guard.
            init_data(get_data_home(), init_db=False, fetch_missing=False)
            runtime = RuntimeBootstrap().bootstrap()
            strategy_runtime_manager.bootstrap_from_runtime(runtime)
            app.state.runtime = runtime
            _attach_runtime_to_app_states(runtime)
        with TestClient(app) as client:
            _login_as_admin(client)
            yield client


def _seed_initialized_state(market_home: Path) -> None:
    state = AppState(
        app_home=str(market_home),
        init_completed=True,
        init_step=WIZARD_FINAL_STEP,
        init_started_at=datetime.datetime.now(),
        init_completed_at=datetime.datetime.now(),
        data_source="tushare",
        tushare_token="seed-token",
        epoch=datetime.date(2024, 1, 1),
        history_years=2,
    )
    init_wizard.save_state(state)


def _seed_market_data(market_home: Path) -> None:
    """Seed the minimal market files required by reopened e2e app instances.

    Args:
        market_home: Temporary market-data home used by the reopened app.
    """
    seed_market_data(market_home)


@contextmanager
def system_settings_e2e_session():
    """Create an initialized and authenticated session for system pages."""
    with TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        app_config_dir = tmp_path / "config-home"
        market_home = tmp_path / "market-data"

        previous_db = capture_sqlite_state()
        _reset_global_state()

        try:
            with open_system_settings_client(app_config_dir, market_home) as client:
                yield SystemSettingsE2ESession(
                    client=client,
                    market_home=market_home,
                    app_config_dir=app_config_dir,
                )
        finally:
            restore_sqlite_state(previous_db)
            _reset_global_state()
            clear_app_config_dir_override()
