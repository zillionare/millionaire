"""Helpers for init-wizard end-to-end sessions without pytest fixtures."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from starlette.testclient import TestClient

from quantide.app_factory import create_app
from quantide.config.paths import clear_app_config_dir_override
from quantide.service.init_wizard import init_wizard
from quantide.web.auth.manager import AuthManager
from quantide.web.pages import init_wizard as init_wizard_page
from quantide.web.pages import wizard_state
from tests.e2e.support.sqlite_state import capture_sqlite_state, restore_sqlite_state
from tests.init_access_support import AccessClient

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


def _reset_init_wizard_page_state() -> None:
    wizard_state._sync_status.clear()
    wizard_state._sync_status.update(_SYNC_STATUS_TEMPLATE)
    init_wizard_page._set_download_error(None)
    init_wizard_page._set_reconfigure_mode(False)


def _reset_global_state() -> None:
    init_wizard._state = None
    AuthManager._instance = None
    _reset_init_wizard_page_state()


@dataclass
class InitWizardE2ESession:
    """Runtime objects used by an init-wizard e2e test."""

    client: TestClient
    market_home: Path
    app_config_dir: Path


@contextmanager
def init_wizard_e2e_session(*, warm_cache: bool = False):
    """Create a fully isolated init-wizard e2e session."""
    with TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        app_config_dir = tmp_path / "config-home"
        market_home = tmp_path / "market-data"

        previous_db = capture_sqlite_state()
        _reset_global_state()

        try:
            app = create_app(
                app_config_dir=app_config_dir,
                enforce_single_instance=False,
                warm_cache=warm_cache,
            )
            with (
                TestClient(app) as client,
                patch(
                    "quantide.service.data_source_access.create_probe_client",
                    side_effect=lambda token: AccessClient(),
                ),
            ):
                yield InitWizardE2ESession(
                    client=client,
                    market_home=market_home,
                    app_config_dir=app_config_dir,
                )
        finally:
            restore_sqlite_state(previous_db)
            _reset_global_state()
            clear_app_config_dir_override()
