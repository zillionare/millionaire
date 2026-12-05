"""Pure-function contract of the skill export status and outdated verdict."""

from __future__ import annotations

import shlex

import pytest

from quantide.service.skill_cli import (
    STATUS_INSTALLED,
    STATUS_UNCHANGED,
    STATUS_UPDATED,
    SkillFacts,
    _Destination,
    _install_status,
    _is_outdated,
    _quote_shell_path,
)

SKILL_ID = "millionaire-factor-mining"


def _facts(version: str | None, plugin_api: int | None) -> SkillFacts:
    return SkillFacts(SKILL_ID, version, plugin_api)


def test_a_copy_that_matches_both_fields_is_current():
    assert not _is_outdated(_facts("0.6.0", 1), app_version="0.6.0", plugin_api_version=1)


@pytest.mark.parametrize(
    "facts",
    [
        _facts("0.5.0", 1),
        _facts("0.6.0", 0),
        _facts("0.6.0", None),
        _facts(None, 1),
    ],
)
def test_lagging_or_missing_contract_fields_are_outdated(facts):
    assert _is_outdated(facts, app_version="0.6.0", plugin_api_version=1)


def test_a_newer_copy_is_not_outdated_so_export_never_downgrades_it():
    assert not _is_outdated(_facts("0.7.0", 2), app_version="0.6.0", plugin_api_version=1)


def test_status_reports_installed_updated_and_unchanged():
    current = _facts("0.6.0", 1)

    assert _install_status(_Destination(True, None, None, ""), current) == STATUS_INSTALLED
    assert _install_status(_Destination(True, "0.4.0", 1, ""), current) == STATUS_UPDATED
    assert _install_status(_Destination(True, "0.6.0", 0, ""), current) == STATUS_UPDATED
    assert _install_status(_Destination(True, "0.6.0", 1, ""), current) == STATUS_UNCHANGED


def test_a_newer_installed_copy_stays_unchanged():
    destination = _Destination(True, "0.7.0", 2, "")

    assert _install_status(destination, _facts("0.6.0", 1)) == STATUS_UNCHANGED


@pytest.mark.parametrize(
    "path",
    [
        "/home/u/.claude/skills",
        "/home/u/Agent Skills/opencode root",
        "/home/u/it's shared/skills",
        "/home/u/a $dollar & ampersand/skills",
    ],
)
def test_posix_quoting_round_trips_through_the_shell(path):
    quoted = _quote_shell_path(path, windows=False)

    assert shlex.split(f"millionaire skill install --target {quoted}") == [
        "millionaire",
        "skill",
        "install",
        "--target",
        path,
    ]


def test_windows_quoting_uses_powershell_single_quotes():
    assert _quote_shell_path(r"C:\Agent Skills\it's", windows=True) == (r"'C:\Agent Skills\it''s'")
