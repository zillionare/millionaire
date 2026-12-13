"""Render FastHTML layouts registered through plain Starlette routes.

Handlers wired with :class:`starlette.routing.Route` bypass FastHTML's own
response wrapping, so returning ``to_xml(layout.render())`` emits body markup
only: no ``<head>``, no theme CSS and no local HTMX. ``render_layout`` rebuilds
the document from the installation's local default headers plus
``AppTheme.headers()`` and still answers HTMX navigation with fragments.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import Body, Head, Html, Title, to_xml
from fasthtml.core import def_hdrs
from starlette.requests import Request
from starlette.responses import HTMLResponse

# Importing the application module replaces FastHTML's CDN header globals with
# the local vendor bundle before ``def_hdrs`` is evaluated.
import quantide.web.application  # noqa: E402,F401
from quantide.web.theme import AppTheme

_HEAD_TAGS = frozenset({"title", "meta", "link", "style", "base"})
_FRAGMENT_VARY = "HX-Request, HX-History-Restore-Request"


def _is_fragment_request(request: Request) -> bool:
    """Mirror FastHTML's full-page check for HTMX partial navigation."""
    headers = request.headers
    if str(headers.get("hx-request", "")).lower() != "true":
        return False
    return not headers.get("hx-history-restore-request")


def _page_headers() -> tuple[Any, ...]:
    """Local FastHTML defaults (HTMX, surreal, viewport) plus app theme assets."""
    return (*def_hdrs(), *AppTheme.headers())


def _as_elements(rendered: Any) -> tuple[Any, ...]:
    return tuple(rendered) if isinstance(rendered, (tuple, list)) else (rendered,)


def page_document(rendered: Any, *, title: str | None = None) -> Any:
    """Wrap rendered layout elements in a complete HTML document."""
    elements = _as_elements(rendered)
    heads = [element for element in elements if getattr(element, "tag", "") in _HEAD_TAGS]
    body = [element for element in elements if getattr(element, "tag", "") not in _HEAD_TAGS]
    if not any(getattr(element, "tag", "") == "title" for element in heads):
        heads.insert(0, Title(title or "millionaire"))
    return Html(Head(*heads, *_page_headers()), Body(*body))


def render_layout(request: Request, layout: Any) -> HTMLResponse:
    """Render ``layout`` as a themed page, or a fragment for HTMX navigation."""
    rendered = layout.render(request)
    if _is_fragment_request(request):
        return HTMLResponse(to_xml(rendered), headers={"Vary": _FRAGMENT_VARY})
    return HTMLResponse(
        to_xml(page_document(rendered, title=getattr(layout, "title", None))),
        headers={"Vary": _FRAGMENT_VARY},
    )


__all__ = ["page_document", "render_layout"]
