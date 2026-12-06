"""Design-system regressions for readable action links."""

from __future__ import annotations

from fasthtml.common import to_xml

from quantide.web.design_system import DesignSystem


def test_white_text_links_are_excluded_from_the_brand_hover_color() -> None:
    css = to_xml(DesignSystem.css())

    assert "a:not(.text-white):hover { color: var(--brand); }" in css


def test_compact_send_icon_overrides_vendor_full_width_submit_buttons() -> None:
    css = to_xml(DesignSystem.css())

    assert '.q-send-icon[type="submit"] {' in css
    assert "width: 24px; height: 24px; min-width: 24px; max-width: 24px;" in css
    assert "background: transparent;" in css
    assert ".q-send-icon:hover" in css
