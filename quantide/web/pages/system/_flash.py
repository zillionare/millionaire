"""Shared flash/banner helpers for system settings pages."""

from __future__ import annotations

from typing import Any

from fasthtml.common import Div

_TONE_CLASSES = {
    "success": ("bg-green-50", "border-green-200", "text-green-700"),
    "error": ("bg-red-50", "border-red-200", "text-red-700"),
}


def flash_banner(message: str, tone: str = "success") -> Div:
    """Render one inline success/error banner."""
    bg, border, text = _TONE_CLASSES.get(tone, _TONE_CLASSES["success"])
    return Div(message, cls=f"mb-4 rounded-lg border px-4 py-3 text-sm {bg} {border} {text}")


def flash_banners(
    *, success_message: str | None = None, error_message: str | None = None
) -> list[Any]:
    """Render the optional success/error pair used by settings pages."""
    banners: list[Any] = []
    if success_message:
        banners.append(flash_banner(success_message, "success"))
    if error_message:
        banners.append(flash_banner(error_message, "error"))
    return banners


__all__ = ["flash_banner", "flash_banners"]
