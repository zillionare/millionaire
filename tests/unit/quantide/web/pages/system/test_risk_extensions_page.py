"""The risk-extension page is independent of the datasource page."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.e2e.support.system_settings_session import system_settings_e2e_session


def test_risk_extension_page_is_mounted_and_linked() -> None:
    from quantide.web.pages.system import risk_extensions

    assert risk_extensions.system_risk_extensions_app is not None

    with system_settings_e2e_session() as session:
        response = session.client.get("/system/risk-extensions/", follow_redirects=True)
        assert response.status_code == 200
        assert "风控扩展" in response.text
        assert "用户风控扩展（可选）" in response.text
        assert "/system/risk-extensions/copy-example" in response.text


def test_risk_extension_redirects_without_trailing_slash() -> None:
    with system_settings_e2e_session() as session:
        response = session.client.get("/system/risk-extensions", follow_redirects=False)
    assert response.status_code in {301, 302, 303, 307, 308}
    assert "/system/risk-extensions" in response.headers["location"]


def test_datasource_page_no_longer_hosts_risk_extension() -> None:
    with system_settings_e2e_session() as session:
        response = session.client.get("/system/datasource/", follow_redirects=True)
    assert response.status_code == 200
    assert "用户风控扩展" not in response.text
    assert "复制教学模板并启用" not in response.text


def test_copy_example_enable_and_disable_are_scoped_to_extension_dir() -> None:
    with system_settings_e2e_session() as session:
        response = session.client.post(
            "/system/risk-extensions/copy-example", follow_redirects=True
        )
        assert response.status_code == 200
        assert "教学风控模板已复制并启用" in response.text
        assert "已启用" in response.text

        extension_dir = Path(session.app_config_dir) / "extensions"
        assert (extension_dir / "risk_extensions.py").is_file()
        state = json.loads(
            (extension_dir / "risk-extensions.json").read_text(encoding="utf-8")
        )
        assert state == {"enabled": True}

        response = session.client.post("/system/risk-extensions/disable", follow_redirects=True)
        assert response.status_code == 200
        assert "用户风控扩展已停用" in response.text
        state = json.loads(
            (extension_dir / "risk-extensions.json").read_text(encoding="utf-8")
        )
        assert state == {"enabled": False}
        assert (extension_dir / "risk_extensions.py").is_file()

        response = session.client.post("/system/risk-extensions/enable", follow_redirects=True)
        assert response.status_code == 200
        assert "用户风控扩展已启用" in response.text


@pytest.mark.parametrize("route", ["/enable", "/copy-example", "/disable"])
def test_risk_extension_routes_require_admin(route: str, monkeypatch) -> None:
    from quantide.web.pages.system import risk_extensions

    handler = {
        "/enable": risk_extensions.enable_risk_extension,
        "/copy-example": risk_extensions.copy_example_risk_extension,
        "/disable": risk_extensions.disable_risk_extension,
    }[route]
    request = MagicMock()
    request.session = {}

    # The denied path must return 403 *and* never touch the extension state.
    monkeypatch.setattr(
        risk_extensions,
        "configure_risk_extension",
        lambda *args, **kwargs: pytest.fail("denied request must not change the extension"),
    )

    import asyncio

    denied = asyncio.run(handler(request))

    assert denied is not None
    assert denied.status_code == 403
