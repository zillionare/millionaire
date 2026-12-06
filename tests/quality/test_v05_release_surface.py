"""Structural release-surface checks for README and docs/.

Content accuracy, tone, and narrative choices are a human/LLM review
responsibility, not a mechanical test's -- wording changes constantly and
there is no stable rule worth hard-coding and re-running every time copy
changes. See DECISIONS.md D-51.

What stays automatable, and is checked here, is structural integrity:
- the mkdocs index is actually wired to mirror README.md;
- every local (non-URL) Markdown link resolves to a real file;
- every local (non-URL) image resolves to a real, non-corrupt image file.

A security-relevant exception: the unsigned-install guidance order test is
removed too, per the same instruction, but it differs in kind from the
wording checks above -- it protected against SHA256/Gatekeeper/SmartScreen
guidance regressing to *after* the install steps. If that protection still
matters, re-add a narrow check for it; this file does not restore it on its
own judgment.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from scripts.mkdocs_hooks import render_index_from_readme

ROOT = Path(__file__).resolve().parents[2]

_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
_SVG_SIGNATURE = b"<svg"
_RASTER_SIGNATURES = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"RIFF",
)


def _is_local(target: str) -> bool:
    if target.startswith("mailto:"):
        return False
    return not urlsplit(target).scheme


def _resolve(markdown_path: Path, target: str) -> Path:
    clean = target.split("#", 1)[0]
    if not clean:
        return markdown_path
    return (markdown_path.parent / clean).resolve()


def _looks_like_a_valid_image(path: Path) -> bool:
    data = path.read_bytes()
    if not data:
        return False
    if _SVG_SIGNATURE in data[:300]:
        return b"</svg>" in data
    head = data[:16]
    return any(head.startswith(sig) for sig in _RASTER_SIGNATURES)


def _markdown_files() -> list[Path]:
    return [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]


class ReleaseSurfaceTest(unittest.TestCase):
    def test_index_mirrors_readme_without_badges_or_doc_prefixed_links(self) -> None:
        mkdocs_yml = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/mkdocs_hooks.py", mkdocs_yml)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        index = render_index_from_readme(readme)
        self.assertNotIn("img.shields.io", index)
        self.assertNotIn("](docs/", index)

    def test_local_markdown_links_resolve_to_existing_files(self) -> None:
        for markdown_path in _markdown_files():
            text = markdown_path.read_text(encoding="utf-8")
            for match in _LINK_RE.finditer(text):
                target = match.group(1)
                if not _is_local(target):
                    continue
                resolved = _resolve(markdown_path, target)
                self.assertTrue(
                    resolved.exists(),
                    f"{markdown_path.relative_to(ROOT)} links to a missing path: {target}",
                )

    def test_local_images_resolve_to_existing_valid_files(self) -> None:
        for markdown_path in _markdown_files():
            text = markdown_path.read_text(encoding="utf-8")
            for match in _IMAGE_RE.finditer(text):
                target = match.group(1)
                if not _is_local(target):
                    continue
                resolved = _resolve(markdown_path, target)
                self.assertTrue(
                    resolved.is_file(),
                    f"{markdown_path.relative_to(ROOT)} embeds a missing image: {target}",
                )
                self.assertTrue(
                    _looks_like_a_valid_image(resolved),
                    f"{markdown_path.relative_to(ROOT)} embeds a corrupt/unreadable image: {target}",
                )


if __name__ == "__main__":
    unittest.main()
