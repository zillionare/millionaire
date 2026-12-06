r"""WinSW config/data pairing: a mismatched job must never be allowed.

The reviewer's counterexample: a WinSW job whose ``QUANTIDE_CONFIG_HOME`` points
at profile A and ``QUANTIDE_DATA_HOME`` at a different profile B still returned
``0/current``. The preflight dropped the resolved data root and only exported
``QUANTIDE_CONFIG_HOME``, so the candidate checked A in isolation.

These cases pin the correct behaviour using real frozen SQLite profiles with
distinct ``profile_id`` values:

* A/A (same directory) and a genuinely paired separate root are allowed;
* cross-profile config/data, environment pointing at a third root, and a stale
  saved ``app_home`` that disagrees with the registered data root are refused as
  ambiguous -- never silently checked against another root;
* a custom WinSW root is preserved, not reset to the default.

Only temporary copies and fake runtimes are used; no real install/service.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.service import host_service, windows_upgrade

REPO = Path(__file__).resolve().parents[4]
FIXTURE = REPO / "tests" / "assets" / "upgrade" / "v06_v1_baseline"


def _fixture_profile(root: Path) -> Path:
    target = root / "profile"
    shutil.copytree(FIXTURE, target, ignore=shutil.ignore_patterns("expected.json"))
    return target


def _fresh_profile(root: Path) -> Path:
    target = root / "other"
    target.mkdir(parents=True)
    initialize_v1_profile(target)
    return target


def _winsw(base: Path, config: Path, data: Path) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    xml = base / "millionaire-service.xml"
    xml.write_text(
        "<?xml version='1.0' encoding='utf-8'?><service><id>millionaire</id>"
        f'<env name="QUANTIDE_CONFIG_HOME" value="{config}" />'
        f'<env name="QUANTIDE_DATA_HOME" value="{data}" />'
        "</service>",
        encoding="utf-8",
    )
    return xml


def _candidate_check(monkeypatch, base: Path):
    """Run the real prepare with the real in-process candidate runtime."""

    def run(service_xml: Path):
        monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
        monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(base / "unset-config"))
        monkeypatch.setenv("QUANTIDE_DATA_HOME", str(base / "unset-data"))
        return windows_upgrade.prepare_upgrade(
            service_xml=service_xml, candidate_python=sys.executable
        )

    return run


def test_same_directory_profile_is_allowed(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    profile = _fixture_profile(base)
    xml = _winsw(base, profile, profile)
    decision = _candidate_check(monkeypatch, base)(xml)
    assert decision.allowed is True and decision.verdict == "current"


def test_separate_roots_must_be_genuinely_paired(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    # A real separate-root profile: initialize config and data as one pair.
    config = base / "config"
    data = base / "data"
    config.mkdir(parents=True)
    data.mkdir()
    initialize_v1_profile(config, data_home=data)
    xml = _winsw(base, config, data)
    decision = _candidate_check(monkeypatch, base)(xml)
    assert decision.allowed is True and decision.verdict == "current"


def test_cross_profile_config_and_data_is_refused(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    profile_a = _fixture_profile(base)  # profile ...0001
    profile_b = _fresh_profile(base)  # different profile_id
    xml = _winsw(base, profile_a, profile_b)
    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        _candidate_check(monkeypatch, base)(xml)
    assert caught.value.code == "PROFILE_AMBIGUOUS"


def test_registered_data_root_the_candidate_will_not_use_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    """A same-directory manifest wins over the env; if that diverges, refuse.

    Setting only ``QUANTIDE_DATA_HOME`` is not enough: for a same-directory
    profile the co-located ``data_manifest.json`` wins, so the candidate reads
    the config's own data even though the WinSW job registers a different data
    root. When the candidate's actually resolved data root differs from the
    registered one, this must be reported as ambiguous -- not checked against
    the other root and allowed.
    """
    base = tmp_path / "service base"
    profile_a = _fixture_profile(base)  # same-directory, profile ...0001
    # A second data root carrying the *same* profile id, so the manifest pairing
    # passes but the candidate still resolves A's own co-located data.
    data_b = base / "registered-data"
    data_b.mkdir()
    shutil.copy2(profile_a / "data_manifest.json", data_b / "data_manifest.json")
    xml = _winsw(base, profile_a, data_b)
    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        _candidate_check(monkeypatch, base)(xml)
    assert caught.value.code in {"PROFILE_AMBIGUOUS", "PROFILE_DATA_MISMATCH"}


def test_stale_saved_app_home_is_refused(tmp_path: Path, monkeypatch) -> None:
    """A saved app_home that disagrees with the registered data root is ambiguous."""
    base = tmp_path / "service base"
    config = base / "config"
    data = base / "data"
    stale = base / "stale-home"
    config.mkdir(parents=True)
    data.mkdir()
    stale.mkdir()
    initialize_v1_profile(config, data_home=data)
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO app_state (id, app_home) VALUES (1, ?)", (str(stale),)
        )
        connection.commit()
    xml = _winsw(base, config, data)
    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        _candidate_check(monkeypatch, base)(xml)
    assert caught.value.code in {"PROFILE_AMBIGUOUS", "PROFILE_DATA_MISMATCH"}


def test_custom_winsw_root_is_not_reset_to_default(tmp_path: Path, monkeypatch) -> None:
    """The resolver keeps a custom (non-default) service root verbatim."""
    base = tmp_path / "custom-service"
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    profile = base / "custom-profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    xml = _winsw(base, profile, profile)
    config, data = host_service.resolve_winsw_profile(xml)
    assert config == profile and data == profile
    assert config != Path("/var/lib/millionaire/config")


def test_postinstall_reregistration_keeps_custom_root(tmp_path: Path, monkeypatch) -> None:
    """Re-registering the service after install keeps the custom roots verbatim.

    The postinstall step writes a fresh WinSW XML from the effective roots; a
    custom (non-default) profile must survive that rewrite instead of silently
    reverting to ``<base>/config``/``<base>/data``.
    """
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace
    from unittest.mock import patch

    base = tmp_path / "custom-service"
    profile = base / "custom-profile"
    shutil.copytree(FIXTURE, profile, ignore=shutil.ignore_patterns("expected.json"))
    install = tmp_path / "install"
    install.mkdir()
    fake_sys = SimpleNamespace(platform="win32", executable=sys.executable)
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(profile))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(profile))
    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=install),
        patch.object(host_service, "_run") as manager,
    ):
        manager.return_value.returncode = 0
        host_service._install_windows()

    root = ET.parse(install / "millionaire-service.xml").getroot()
    env = {
        element.get("name"): element.get("value")
        for element in root.findall("env")
        if element.get("name")
    }
    assert env["QUANTIDE_CONFIG_HOME"] == str(profile)
    assert env["QUANTIDE_DATA_HOME"] == str(profile)
    # Not the default base roots.
    assert env["QUANTIDE_CONFIG_HOME"] != str(base / "config")
    # The rewritten job still resolves to the same custom pair.
    assert host_service.resolve_winsw_profile(install / "millionaire-service.xml") == (
        profile,
        profile,
    )


def test_real_cli_refuses_cross_profile_pair(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    profile_a = _fixture_profile(base)
    profile_b = _fresh_profile(base)
    xml = _winsw(base, profile_a, profile_b)
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
        "MILLIONAIRE_SERVICE_HOME": str(base),
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "quantide.service.windows_upgrade",
            "prepare",
            "--service-xml",
            str(xml),
            "--candidate-python",
            sys.executable,
        ],
        env={**env, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False and payload["code"] == "PROFILE_AMBIGUOUS"
