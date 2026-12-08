"""Installed profiles must remain protected throughout wizard reconfiguration."""

import datetime as dt
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from quantide.data.models.app_state import AppState
from quantide.service.init_wizard import init_wizard
from quantide.web.auth.guard import AuthGuard


class _Session:
    """Supply trusted session state for the middleware under test (no cookies/keys)."""

    def __init__(self, app, session):
        self.app = app
        self.session = session

    async def __call__(self, scope, receive, send):
        scope["session"] = self.session
        return await self.app(scope, receive, send)


def _client(session, role, effects):
    async def action(req: Request):
        effects.append(req.url.path)
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/init-wizard/step/5", action, methods=["POST"])])
    user = SimpleNamespace(role=role, active=True) if role else None
    return TestClient(_Session(AuthGuard(app, SimpleNamespace(get_user=lambda _: user)), session))


@pytest.mark.parametrize("role,code", [(None, 401), ("user", 403), ("admin", 200)])
def test_reconfiguration_never_reopens_public_setup(db, role, code):
    # A legacy completed profile can lack its completion timestamp. Moving the
    # step and subsequently resetting the wizard must both preserve ownership.
    prev = init_wizard.get_state(force_refresh=True)
    try:
        init_wizard.save_state(AppState(init_completed=True, init_step=7))
        init_wizard.update_step(1)
        for reset in (False, True):
            if reset:
                init_wizard.reset_initialization()
            effects = []
            with _client({"initializing": True}, role, effects) as client:
                assert client.post("/init-wizard/step/5").status_code == code
            assert effects == (["/init-wizard/step/5"] if role == "admin" else [])
    finally:
        init_wizard.save_state(prev)


def test_first_install_is_public_but_read_errors_are_not(db, monkeypatch):
    prev = init_wizard.get_state(force_refresh=True)
    try:
        init_wizard.save_state(AppState(init_step=2, init_started_at=dt.datetime(2026, 1, 1)))
        effects = []
        with _client({}, None, effects) as client:
            assert client.post("/init-wizard/step/5").status_code == 200

            def unreadable():
                raise RuntimeError("profile unavailable")

            monkeypatch.setattr(init_wizard, "is_first_install", unreadable)
            assert client.post("/init-wizard/step/5").status_code == 401
        assert effects == ["/init-wizard/step/5"]
    finally:
        init_wizard.save_state(prev)
