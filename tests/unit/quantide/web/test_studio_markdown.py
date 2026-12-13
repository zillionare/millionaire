"""Studio replies render as safe Markdown without leaking into the shared head.

The browser renderer is exercised end-to-end in the offline Node harness of
``tests/unit/quantide/web/test_studio_markdown_js.py``.  These tests pin the
server contract: assistant text is inert, the page only loads the small studio
renderer, and the vendored bundles stay local and licensed.
"""

from __future__ import annotations

from pathlib import Path

import lxml.html
from fasthtml.common import to_xml

from quantide.web.pages.factors_studio import _message_bubble
from quantide.web.pages.studio_markdown import markdown_source, studio_markdown_assets
from tests.e2e.support.system_settings_session import system_settings_e2e_session

FORM = {
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-4o-mini",
    "api_key": "sk-web-secret-4321",
}


def test_assistant_message_is_inert_markdown_source() -> None:
    html = to_xml(_message_bubble({"role": "assistant", "content": "## 结论\n\n| a | b |"}))

    assert 'data-studio-markdown="true"' in html
    assert 'data-markdown-source="true"' in html
    assert "## 结论" in html
    # The raw model text is escaped text, not markup the browser would run.
    assert "<table>" not in html
    assert "<h2>" not in html


def test_assistant_message_escapes_model_html() -> None:
    html = to_xml(_message_bubble({"role": "assistant", "content": "<script>alert(1)</script>"}))

    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_user_message_is_never_markup() -> None:
    html = to_xml(_message_bubble({"role": "user", "content": "<b>x</b>"}))

    assert "&lt;b&gt;" in html
    assert "<b>" not in html


def test_studio_assets_are_page_scoped() -> None:
    html = to_xml(studio_markdown_assets())

    assert "/static/studio-markdown.js" in html
    assert "/static/studio-markdown.css" in html
    # The heavy bundles load only when a reply needs them.
    for asset in ("markdown-it", "katex", "mermaid", "highlight"):
        assert asset not in html


def test_studio_page_loads_the_renderer_once() -> None:
    with system_settings_e2e_session() as session:
        session.client.post("/system/ai/save", data=FORM, follow_redirects=False)
        response = session.client.get("/factors/studio")
        assert response.status_code == 200
        tree = lxml.html.fromstring(response.text)

        scripts = tree.xpath("//script[@src='/static/studio-markdown.js?v=1']")
        assert len(scripts) == 1
        assert scripts[0].get("defer") is not None
        assert tree.xpath("//link[@href='/static/studio-markdown.css?v=1']")

        # Nothing heavy joins the shared head on this page.
        for asset in ("mermaid-8.14.0", "katex-0.16.11", "markdown-it-14.1.0", "highlight-11.9.0"):
            assert asset not in response.text


def test_studio_assets_are_served_locally() -> None:
    with system_settings_e2e_session() as session:
        for asset in ("studio-markdown.js", "studio-markdown.css"):
            response = session.client.get(f"/static/{asset}?v=1")
            assert response.status_code == 200
            assert response.headers.get("cache-control") == "public, max-age=300"


def test_vendored_rich_text_bundles_are_present_and_licensed() -> None:
    vendor = Path(__file__).resolve().parents[4] / "quantide/web/static/vendor"
    expected = {
        "markdown-it-14.1.0.min.js": "markdown-it.txt",
        "katex-0.16.11.min.js": "katex.txt",
        "katex-0.16.11-local.min.css": "katex.txt",
        "texmath-1.0.0.js": "markdown-it-texmath.txt",
        "highlight-11.9.0.min.js": "highlightjs.txt",
        "highlightjs-11.9.0.min.css": "highlightjs.txt",
        "mermaid-8.14.0.min.js": "mermaid.txt",
    }
    for name, license_name in expected.items():
        assert (vendor / name).is_file(), name
        assert (vendor / "licenses" / license_name).is_file(), license_name
    # KaTeX fonts are served from the local static tree, never a CDN.
    css = (vendor / "katex-0.16.11-local.min.css").read_text(encoding="utf-8")
    assert "https://" not in css and "http://" not in css
    assert "/static/vendor/katex-fonts/" in css
    assert (vendor / "katex-fonts" / "KaTeX_Main-Regular.woff2").is_file()


def test_vendored_bundles_stay_inside_the_static_payload_budget() -> None:
    from scripts import check_web_payload

    sizes = check_web_payload.measure(
        {
            "/static/vendor/markdown-it-14.1.0.min.js",
            "/static/vendor/katex-0.16.11.min.js",
            "/static/vendor/katex-0.16.11-local.min.css",
            "/static/vendor/texmath-1.0.0.js",
            "/static/vendor/highlight-11.9.0.min.js",
            "/static/vendor/highlightjs-11.9.0.min.css",
            "/static/vendor/mermaid-8.14.0.min.js",
        }
    )

    problems = check_web_payload.budget_violations(
        sizes,
        total_budget=check_web_payload.PAGE_BUDGET,
        label="studio rich text",
    )
    assert problems == []
    # The whole rich-text set is still smaller than the page budget the gate
    # applies to a single module, even though it loads only on demand.
    assert sum(size.compressed for size in sizes) <= check_web_payload.PAGE_BUDGET


def test_studio_declares_the_bundles_the_renderer_fetches() -> None:
    from quantide.web.pages.studio_markdown import RICH_TEXT_VENDOR_ASSETS

    vendor = Path(__file__).resolve().parents[4] / "quantide/web/static/vendor"
    for url in RICH_TEXT_VENDOR_ASSETS:
        assert url.startswith("/static/vendor/")
        assert (vendor / url.removeprefix("/static/vendor/")).is_file(), url
    script = (vendor.parent / "studio-markdown.js").read_text(encoding="utf-8")
    for url in RICH_TEXT_VENDOR_ASSETS:
        assert url.removeprefix("/static/vendor/") in script, url


def test_markdown_source_keeps_the_original_text() -> None:
    content = "# 标题\n\n```python\nx = 1\n```"
    html = to_xml(markdown_source(content))

    assert html.count("data-markdown-source") == 1
    assert "# 标题" in html
