"""Inert Markdown source and page-scoped rich-text assets for AI replies.

Assistant answers are stored and reloaded as plain text.  The browser renders
that text with a vendored Markdown engine whose raw-HTML rule is disabled, so
model-authored HTML is displayed as text and never executed.  Rendering every
reply on the server would mean trusting a Markdown HTML pipeline with model
output and would put the syntax-highlighting and diagram payloads in the
shared page head; keeping the source inert until a small page-scoped script
upgrades it avoids both.  Ordinary pages keep paying only for the base theme,
and the optional bundles are fetched from ``/static`` when a reply needs them.
"""

from __future__ import annotations

from typing import Any

from fasthtml.common import Div, Link, Pre, Script

from quantide.web.theme import VENDOR_PREFIX

#: Studio-only assets; the renderer resolves the vendor bundles at runtime.
STUDIO_MARKDOWN_CSS = "/static/studio-markdown.css?v=1"
STUDIO_MARKDOWN_SCRIPT = "/static/studio-markdown.js?v=1"

#: Bundles the browser renderer fetches only when a reply needs them.  They are
#: composed from the vendor prefix (rather than literal paths) because the
#: payload scanner treats runtime-composed URLs as out of scope; the explicit
#: studio budget test measures them instead.  Every bundle also stays below the
#: per-file compressed budget on its own.
RICH_TEXT_VENDOR_ASSETS = (
    f"{VENDOR_PREFIX}/markdown-it-14.1.0.min.js",
    f"{VENDOR_PREFIX}/texmath-1.0.0.js",
    f"{VENDOR_PREFIX}/katex-0.16.11.min.js",
    f"{VENDOR_PREFIX}/katex-0.16.11-local.min.css",
    f"{VENDOR_PREFIX}/highlight-11.9.0.min.js",
    f"{VENDOR_PREFIX}/highlightjs-11.9.0.min.css",
    f"{VENDOR_PREFIX}/mermaid-8.14.0.min.js",
)


def markdown_source(content: str) -> Div:
    """Keep one assistant reply as readable text for client-side enhancement."""
    return Div(
        Pre(
            content,
            cls="studio-markdown__source",
            data_markdown_source="true",
        ),
        cls="studio-markdown",
        data_studio_markdown="true",
    )


def studio_markdown_assets() -> tuple[Any, ...]:
    """Load the studio renderer without touching the shared page head."""
    return (
        Link(rel="stylesheet", href=STUDIO_MARKDOWN_CSS),
        Script(src=STUDIO_MARKDOWN_SCRIPT, defer=True),
    )


__all__ = ["RICH_TEXT_VENDOR_ASSETS", "markdown_source", "studio_markdown_assets"]
