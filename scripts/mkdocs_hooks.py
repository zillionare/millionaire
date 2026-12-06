"""MkDocs hooks that render ``docs/index.md`` directly from ``README.md``."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_DEFAULT_REPO_URL = "https://github.com/zillionare/millionaire"
_BADGE_LINE_RE = re.compile(r"^\s*\[!\[[^\]]*\]\(https://img\.shields\.io/[^)]+\)\]\([^)]+\)\s*$")
_ROOT_FILE_LINKS = ("LICENSE", "pyproject.toml")
_MKDOCS_ANCHOR_REWRITES = {
    "native-installation.md#先校验再放行": "native-installation.md",
    "ai-development.md#进阶接入外部-coding-agent-与-cli-闭环": "ai-development.md",
}


def _strip_external_badges(markdown: str) -> str:
    """Remove third-party badge image rows so the MkDocs site stays self-contained."""
    lines = [line for line in markdown.splitlines() if not _BADGE_LINE_RE.match(line)]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip() + "\n"


def _rewrite_links(markdown: str, repo_url: str) -> str:
    """Rewrite root-relative README links into ``docs/``-relative MkDocs links."""
    updated = markdown.replace("](docs/", "](")
    for old_target, new_target in _MKDOCS_ANCHOR_REWRITES.items():
        updated = updated.replace(f"]({old_target})", f"]({new_target})")
    base = repo_url.rstrip("/")
    for filename in _ROOT_FILE_LINKS:
        updated = updated.replace(f"]({filename})", f"]({base}/blob/main/{filename})")
    return updated


def render_index_from_readme(readme_text: str, *, repo_url: str = _DEFAULT_REPO_URL) -> str:
    """Transform repository ``README.md`` content into MkDocs ``docs/index.md`` Markdown."""
    return _rewrite_links(_strip_external_badges(readme_text), repo_url)


def _readme_path(config: Any) -> Path:
    config_file = config.get("config_file_path")
    root = Path(config_file).resolve().parent if config_file else Path.cwd()
    return root / "README.md"


def on_page_markdown(markdown: str, *, page: Any, config: Any, files: Any) -> str:
    """Populate ``docs/index.md`` from ``README.md`` at build and serve time."""
    del files
    if getattr(getattr(page, "file", None), "src_uri", "") != "index.md":
        return markdown
    readme = _readme_path(config)
    if not readme.is_file():
        return markdown
    repo_url = str(config.get("repo_url") or _DEFAULT_REPO_URL)
    return render_index_from_readme(readme.read_text(encoding="utf-8"), repo_url=repo_url)


def on_serve(server: Any, *, config: Any, builder: Any) -> Any:
    """Watch ``README.md`` so ``mkdocs serve`` reloads automatically on edits."""
    readme = _readme_path(config)
    if readme.is_file():
        server.watch(str(readme), builder)
    return server
