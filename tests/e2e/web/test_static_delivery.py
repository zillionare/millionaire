"""Static delivery contract: compress large assets and let browsers cache them."""

from __future__ import annotations

import pytest

from tests.e2e.support.init_wizard_session import init_wizard_e2e_session


@pytest.mark.e2e
@pytest.mark.release_gate
def test_pages_and_vendor_assets_are_compressed_and_cacheable() -> None:
    with init_wizard_e2e_session() as session:
        client = session.client

        page = client.get("/auth/login")
        assert page.status_code == 200
        assert page.headers.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in page.headers.get("vary", "")

        vendor = client.get("/static/vendor/daisyui-4.12.24-full.min.css")
        assert vendor.status_code == 200
        assert vendor.headers.get("content-encoding") == "gzip"
        assert "immutable" in vendor.headers.get("cache-control", "")

        project = client.get("/static/login.css")
        assert project.status_code == 200
        assert project.headers.get("cache-control") == "public, max-age=300"
