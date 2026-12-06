"""Static assets keep their versioned caching rules and are compressed."""

from __future__ import annotations

from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from quantide.web.static_assets import IMMUTABLE_CACHE, SHORT_CACHE, CachedStaticFiles


def _app(directory: Path) -> Starlette:
    app = Starlette(middleware=[Middleware(GZipMiddleware, minimum_size=1024)])
    app.mount("/static", CachedStaticFiles(directory=str(directory)))
    return app


def _client(tmp_path: Path) -> TestClient:
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "lib-1.0.js").write_text("/* vendor */" + "x" * 4096, encoding="utf-8")
    (vendor / "surreal.js").write_text("/* vendor */" + "x" * 4096, encoding="utf-8")
    (tmp_path / "app.js").write_text("/* app */" + "y" * 4096, encoding="utf-8")
    return TestClient(_app(tmp_path))


def test_version_named_vendor_bundles_are_immutable(tmp_path) -> None:
    response = _client(tmp_path).get("/static/vendor/lib-1.0.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == IMMUTABLE_CACHE
    assert "immutable" in response.headers["cache-control"]


def test_unversioned_vendor_files_keep_the_short_window(tmp_path) -> None:
    response = _client(tmp_path).get("/static/vendor/surreal.js")

    assert response.headers["cache-control"] == SHORT_CACHE


def test_project_assets_use_a_short_cache_window(tmp_path) -> None:
    response = _client(tmp_path).get("/static/app.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == SHORT_CACHE


def test_cache_policy_uses_the_mount_relative_path(tmp_path) -> None:
    root = tmp_path / "vendor" / "static"
    root.mkdir(parents=True)
    (root / "app.js").write_text("/* app */" + "y" * 4096, encoding="utf-8")

    response = TestClient(_app(root)).get("/static/app.js")

    assert response.headers["cache-control"] == SHORT_CACHE


def test_large_assets_are_compressed(tmp_path) -> None:
    response = _client(tmp_path).get(
        "/static/vendor/lib-1.0.js", headers={"Accept-Encoding": "gzip"}
    )

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers["vary"]
    assert response.text.startswith("/* vendor */")


def test_clients_without_gzip_receive_identity(tmp_path) -> None:
    response = _client(tmp_path).get(
        "/static/vendor/lib-1.0.js", headers={"Accept-Encoding": "identity"}
    )

    assert "content-encoding" not in response.headers
    assert "Accept-Encoding" in response.headers["vary"]


def test_not_modified_keeps_the_cache_policy(tmp_path) -> None:
    client = _client(tmp_path)
    fresh = client.get("/static/vendor/lib-1.0.js")

    cached = client.get(
        "/static/vendor/lib-1.0.js",
        headers={"If-None-Match": fresh.headers["etag"]},
    )

    assert cached.status_code == 304
    assert cached.headers["cache-control"] == fresh.headers["cache-control"]
    assert cached.headers["vary"] == "Accept-Encoding"


def test_range_requests_stay_uncompressed(tmp_path) -> None:
    response = _client(tmp_path).get(
        "/static/vendor/lib-1.0.js",
        headers={"Accept-Encoding": "gzip", "Range": "bytes=0-1999"},
    )

    assert response.status_code == 206
    assert response.headers["content-encoding"] == "identity"
    assert response.headers["content-range"].startswith("bytes 0-1999/")
    assert len(response.content) == 2000


def test_server_sent_events_are_never_gzipped() -> None:
    app = Starlette(
        routes=[
            Route(
                "/events",
                lambda _request: Response("x" * 4096, media_type="text/event-stream"),
            )
        ],
        middleware=[Middleware(GZipMiddleware, minimum_size=1024)],
    )

    response = TestClient(app).get("/events", headers={"Accept-Encoding": "gzip"})

    assert "content-encoding" not in response.headers
    assert response.text.startswith("xxx")
