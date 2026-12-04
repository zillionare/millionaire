"""Version facts stay in one place and read skill versions from real files."""

from __future__ import annotations

import tomllib
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

import quantide
import quantide.config.branding as branding
import quantide.storage_versions as storage_versions

ROOT = Path(__file__).resolve().parents[3]
SKILL = ROOT / "skills" / "millionaire-factor-mining" / "SKILL.md"


def _pyproject_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)["tool"]["poetry"]["version"]


def test_package_and_pyproject_versions_agree() -> None:
    assert quantide.__version__ == _pyproject_version()


def test_runtime_version_matches_package_version(monkeypatch) -> None:
    monkeypatch.setattr(
        branding,
        "get_branding",
        lambda: branding.Branding(
            edition="millionaire",
            runtime_name="quantide",
            product_name="Millionaire",
            release_package="millionaire",
            company_name="Zillionare",
            support_email="business@quantide.cn",
        ),
    )

    def fake_version(package_name: str) -> str:
        if package_name == "millionaire":
            raise PackageNotFoundError
        return quantide.__version__

    monkeypatch.setattr(branding, "version", fake_version)

    assert branding.get_runtime_version() == quantide.__version__


def test_version_info_reads_skill_version_from_real_file(tmp_path: Path) -> None:
    skill = tmp_path / "SKILL.md"
    skill.write_text(
        "---\n"
        "name: millionaire-factor-mining\n"
        "skill_version: 0.6.0  # must equal app_version\n"
        "plugin_api_version: 1\n"
        "---\n"
        "# Body\n",
        encoding="utf-8",
    )

    info = storage_versions.get_version_info(app_version="9.9.9", skill_path=skill)

    assert info.app_version == "9.9.9"
    assert info.skill_version == "0.6.0"
    assert info.db_schema_version == 1
    assert info.config_version == 1
    assert info.data_layout_version == 1
    assert info.plugin_api_version == 1
    assert info.model_format_version == 1
    assert info.cli_schema_version == "1.0"


def test_version_info_uses_the_shipped_skill_without_inventing_a_version() -> None:
    """Whatever the shipped skill declares is what the version facts report.

    The frontmatter ``skill_version`` is added by the skill-distribution
    package; until then the facts must report ``None`` rather than a
    hardcoded value.
    """
    assert SKILL.is_file()
    declared = storage_versions.parse_skill_frontmatter(
        SKILL.read_text(encoding="utf-8")
    ).get("skill_version") or None

    info = storage_versions.get_version_info(app_version="0.6.0")

    assert info.skill_version == declared


def test_missing_skill_file_is_none(tmp_path: Path) -> None:
    info = storage_versions.get_version_info(
        app_version="0.6.0", skill_path=tmp_path / "missing.md"
    )

    assert info.skill_version is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("no frontmatter\n", {}),
        ("---\nname: x\n", {"name": "x"}),
        ("---\nskill_version:\n---\n", {"skill_version": ""}),
        ("---\nskill_version: '0.1.0'  # note\n---\n", {"skill_version": "0.1.0"}),
        ("---\nname: x\n---\nbody: y\n", {"name": "x"}),
        ("---\nnot a key value line\nname: x\n---\n", {"name": "x"}),
        ("---\n: orphan value\nname: x\n---\n", {"name": "x"}),
    ],
)
def test_parse_skill_frontmatter_variants(text: str, expected: dict[str, str]) -> None:
    assert storage_versions.parse_skill_frontmatter(text) == expected


def test_default_skill_path_prefers_packaged_copy(tmp_path: Path, monkeypatch) -> None:
    package_skill = tmp_path / "skills" / storage_versions.SKILL_ID / "SKILL.md"
    package_skill.parent.mkdir(parents=True)
    package_skill.write_text("---\nskill_version: 7.7.7\n---\n", encoding="utf-8")
    monkeypatch.setattr(
        storage_versions, "__file__", str(tmp_path / "storage_versions.py")
    )

    info = storage_versions.get_version_info(app_version="7.7.7")

    assert info.skill_version == "7.7.7"
