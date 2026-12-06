"""Static assets answered with cache headers that match their versioning."""

from __future__ import annotations

import os
import re
from typing import Any

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

#: Vendor bundles embed their version in the filename, so they never change.
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
#: Project assets reuse filenames; keep a short window and rely on query bumps.
SHORT_CACHE = "public, max-age=300"

#: A version segment such as ``-4.12.24`` or ``@2.0.0`` in the filename.
_VERSIONED_NAME = re.compile(r"(?:^|[-_.@])\d+\.\d+(?:\.\d+)?(?:[-_.]|$)")


class CachedStaticFiles(StaticFiles):
    """Add ``Cache-Control`` so repeat page loads skip the vendor payload."""

    def file_response(
        self,
        full_path: Any,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        # ``super()`` may already have produced a 304; it must carry the same
        # cache policy as the 200 representation it represents.
        response.headers.setdefault("Cache-Control", self._cache_control(scope))
        response.headers.add_vary_header("Accept-Encoding")
        if _has_range_request(scope):
            # Partial content describes uncompressed offsets.  Mark it as
            # identity so GZipMiddleware does not attach a conflicting encoding.
            response.headers.setdefault("Content-Encoding", "identity")
        return response

    @staticmethod
    def _cache_control(scope: Scope) -> str:
        path = str(scope.get("path") or "")
        root = str(scope.get("root_path") or "")
        if root and path.startswith(root):
            path = path[len(root) :]
        relative = path.lstrip("/")
        name = os.path.basename(relative)
        if relative.startswith("vendor/") and _VERSIONED_NAME.search(name):
            return IMMUTABLE_CACHE
        return SHORT_CACHE


def _has_range_request(scope: Scope) -> bool:
    return any(name.lower() == b"range" for name, _value in scope.get("headers", ()))


__all__ = ["CachedStaticFiles", "IMMUTABLE_CACHE", "SHORT_CACHE"]
