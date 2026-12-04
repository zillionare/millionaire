"""Central storage, configuration and format version facts.

This module is the single place for versions that describe persisted state.
Application releases are resolved through ``quantide.config.branding``; skill
versions are read from the shipped ``SKILL.md`` instead of being duplicated
here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from quantide.config.branding import get_runtime_version

DB_SCHEMA_VERSION = 1
CONFIG_VERSION = 1
DATA_LAYOUT_VERSION = 1
PLUGIN_API_VERSION = 1
MODEL_FORMAT_VERSION = 1
MIN_SUPPORTED_DB_SCHEMA = 1
CLI_SCHEMA_VERSION = "1.0"

SKILL_ID = "millionaire-factor-mining"
SKILL_VERSION_KEY = "skill_version"
SKILL_PLUGIN_API_KEY = "plugin_api_version"


@dataclass(frozen=True)
class SkillMetadata:
    """Frontmatter facts of one official ``SKILL.md`` copy."""

    skill_id: str | None
    skill_version: str | None
    plugin_api_version: int | None


@dataclass(frozen=True)
class VersionInfo:
    """Version facts exposed by health, doctor and upgrade diagnostics."""

    app_version: str
    db_schema_version: int
    config_version: int
    data_layout_version: int
    plugin_api_version: int
    model_format_version: int
    cli_schema_version: str
    skill_version: str | None


def parse_skill_frontmatter(text: str) -> Mapping[str, str]:
    """Parse the simple ``key: value`` frontmatter used by official skills."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    values: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if not key:
            continue
        values[key] = value.split("#", 1)[0].strip().strip("\"'")
    return values


def read_skill_version(skill_path: Path) -> str | None:
    """Return ``skill_version`` from a real skill file, or None when absent."""
    try:
        text = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    version = parse_skill_frontmatter(text).get(SKILL_VERSION_KEY, "").strip()
    return version or None


def _default_skill_path() -> Path | None:
    """Find the packaged or source-tree official skill without creating paths."""
    package_skill = Path(__file__).resolve().parent / "skills" / SKILL_ID / "SKILL.md"
    if package_skill.is_file():
        return package_skill
    source_skill = Path(__file__).resolve().parents[1] / "skills" / SKILL_ID / "SKILL.md"
    if source_skill.is_file():
        return source_skill
    return None


def get_version_info(
    *,
    app_version: str | None = None,
    skill_path: Path | None = None,
) -> VersionInfo:
    """Return the current version facts without writing anything."""
    resolved_skill = skill_path if skill_path is not None else _default_skill_path()
    return VersionInfo(
        app_version=app_version if app_version is not None else get_runtime_version(),
        db_schema_version=DB_SCHEMA_VERSION,
        config_version=CONFIG_VERSION,
        data_layout_version=DATA_LAYOUT_VERSION,
        plugin_api_version=PLUGIN_API_VERSION,
        model_format_version=MODEL_FORMAT_VERSION,
        cli_schema_version=CLI_SCHEMA_VERSION,
        skill_version=read_skill_version(resolved_skill) if resolved_skill else None,
    )


__all__ = [
    "CLI_SCHEMA_VERSION",
    "CONFIG_VERSION",
    "DATA_LAYOUT_VERSION",
    "DB_SCHEMA_VERSION",
    "MIN_SUPPORTED_DB_SCHEMA",
    "MODEL_FORMAT_VERSION",
    "PLUGIN_API_VERSION",
    "SKILL_ID",
    "VersionInfo",
    "get_version_info",
    "parse_skill_frontmatter",
    "read_skill_version",
]
