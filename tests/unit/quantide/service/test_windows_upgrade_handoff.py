r"""WinSW handoff: the verified pair must survive prepare -> re-registration.

The reviewer's blocker: ``prepare`` verified profile ``A``, but postinstall
``_install_windows`` either re-read the *current* XML or trusted ambient
``QUANTIDE_*`` environment variables. Neither is bound to this install round's
preflight, so:

* replacing the registered XML with another complete, valid profile ``B`` made
  ``_install_windows`` register ``B`` and call the manager;
* leaving the XML at ``A`` but exporting unrelated ``QUANTIDE_*`` variables that
  point at ``B`` also registered ``B``.

The fix is an explicit same-round handoff record written by ``prepare`` and
required by ``_install_windows`` before it writes the XML or calls the manager.
These cases drive the real ``prepare_upgrade(..., handoff_path=...)`` then the
real ``_install_windows`` generator (fake OS manager, no ambient path env) and
assert the registered pair:

* unchanged XML + record -> keeps ``A``;
* replaced with a valid ``B`` -> refused, original kept, manager not called;
* XML ``A`` + unrelated env ``B`` -> registers ``A`` (env cannot redirect);
* deleted XML or deleted record -> refused, not treated as a fresh install;
* explicit recovery record -> its own pair wins;
* a genuinely fresh install -> default ``<base>/config`` + ``<base>/data``.

The Inno ``[Code]`` is parsed to prove the real installer passes ``--handoff``
(the same interface these tests exercise), and the tests never use the
post-rewrite XML as a reference.

Only temporary SQLite and a fake OS runner are used; no real install/service.
"""

from __future__ import annotations

import os
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from quantide.migrations import initialize_v1_profile
from quantide.service import host_service, windows_upgrade
from quantide.service.winsw_handoff import (
    HANDOFF_FILE_NAME,
    MODE_RECOVERY,
    UpgradeHandoff,
    file_sha256,
    write_handoff,
)

REPO = Path(__file__).resolve().parents[4]
FIXTURE = REPO / "tests" / "assets" / "upgrade" / "v06_v1_baseline"
ISS = REPO / "scripts" / "packaging" / "windows.iss"


def _pair(tmp_path: Path, name: str, *, split: bool) -> tuple[Path, Path]:
    base = tmp_path / "service base"
    base.mkdir(parents=True, exist_ok=True)
    if split:
        config = base / f"{name} cfg"
        data = base / f"{name} data"
        config.mkdir()
        data.mkdir()
        initialize_v1_profile(config, data_home=data)
    else:
        config = base / f"{name} profile"
        shutil.copytree(FIXTURE, config, ignore=shutil.ignore_patterns("expected.json"))
        data = config
    return config, data


def _write_job(install: Path, config: Path, data: Path) -> Path:
    xml = install / "millionaire-service.xml"
    xml.write_text(
        "<?xml version='1.0' encoding='utf-8'?><service><id>millionaire</id>"
        f'<env name="QUANTIDE_CONFIG_HOME" value="{config}" />'
        f'<env name="QUANTIDE_DATA_HOME" value="{data}" />'
        "</service>",
        encoding="utf-8",
    )
    return xml


def _clear_env(monkeypatch) -> None:
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)


def _registered(xml: Path) -> dict[str, str]:
    root = ET.parse(xml).getroot()
    return {
        element.get("name"): element.get("value")
        for element in root.findall("env")
        if element.get("name")
    }


def _reregister(monkeypatch, base: Path, install: Path):
    fake_sys = SimpleNamespace(platform="win32", executable=os.sys.executable)
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=install),
        patch.object(host_service, "_run") as manager,
    ):
        manager.return_value.returncode = 0
        host_service._install_windows()
    return manager


def _prepare(monkeypatch, base: Path, xml: Path) -> None:
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    decision = windows_upgrade.prepare_upgrade(
        service_xml=xml,
        candidate_python=os.sys.executable,
        handoff_path=xml.parent / HANDOFF_FILE_NAME,
    )
    assert decision.allowed is True and decision.verdict == "current"


@pytest.mark.parametrize("split", [False, True], ids=["same-root", "split-roots"])
def test_unchanged_xml_keeps_the_prepared_pair(tmp_path: Path, monkeypatch, split: bool) -> None:
    config, data = _pair(tmp_path, "A", split=split)
    base = tmp_path / "service base"
    install = tmp_path / "install"
    install.mkdir()
    xml = _write_job(install, config, data)
    _clear_env(monkeypatch)
    _prepare(monkeypatch, base, xml)

    _reregister(monkeypatch, base, install)

    registered = _registered(xml)
    assert registered["QUANTIDE_CONFIG_HOME"] == str(config)
    assert registered["QUANTIDE_DATA_HOME"] == str(data)
    assert registered["QUANTIDE_CONFIG_HOME"] != str(base / "config")


def test_valid_replacement_is_refused_and_original_kept(tmp_path: Path, monkeypatch) -> None:
    """The reviewer's first counterexample: XML swapped to a valid profile B."""
    config_a, data_a = _pair(tmp_path, "A", split=True)
    base = tmp_path / "service base"
    install = tmp_path / "install"
    install.mkdir()
    xml = _write_job(install, config_a, data_a)
    _clear_env(monkeypatch)
    _prepare(monkeypatch, base, xml)

    # Replace the registered job with another *complete, valid* profile B.
    config_b, data_b = _pair(tmp_path, "B", split=True)
    replaced = _write_job(install, config_b, data_b)
    before = replaced.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        _reregister(monkeypatch, base, install)

    # Refused before writing, original bytes preserved.
    assert replaced.read_text(encoding="utf-8") == before
    assert _registered(replaced)["QUANTIDE_CONFIG_HOME"] == str(config_b)


def test_unrelated_env_cannot_redirect_the_prepared_pair(tmp_path: Path, monkeypatch) -> None:
    """The reviewer's second counterexample: XML A + unrelated env B registers A."""
    config_a, data_a = _pair(tmp_path, "A", split=True)
    base = tmp_path / "service base"
    install = tmp_path / "install"
    install.mkdir()
    xml = _write_job(install, config_a, data_a)
    _clear_env(monkeypatch)
    _prepare(monkeypatch, base, xml)

    # Ambient variables point at a different, valid profile B, but the XML and
    # the handoff record still say A. This must not redirect the registration.
    config_b, data_b = _pair(tmp_path, "B", split=True)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config_b))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_b))

    _reregister(monkeypatch, base, install)

    registered = _registered(xml)
    assert registered["QUANTIDE_CONFIG_HOME"] == str(config_a)
    assert registered["QUANTIDE_DATA_HOME"] == str(data_a)


def test_deleted_xml_is_refused_not_treated_as_fresh(tmp_path: Path, monkeypatch) -> None:
    config, data = _pair(tmp_path, "A", split=True)
    base = tmp_path / "service base"
    install = tmp_path / "install"
    install.mkdir()
    xml = _write_job(install, config, data)
    _clear_env(monkeypatch)
    _prepare(monkeypatch, base, xml)
    xml.unlink()

    with pytest.raises(ValueError):
        _reregister(monkeypatch, base, install)
    assert not xml.exists()


def test_missing_record_is_refused_not_treated_as_fresh(tmp_path: Path, monkeypatch) -> None:
    config, data = _pair(tmp_path, "A", split=True)
    base = tmp_path / "service base"
    install = tmp_path / "install"
    install.mkdir()
    xml = _write_job(install, config, data)
    _clear_env(monkeypatch)
    _prepare(monkeypatch, base, xml)
    (install / HANDOFF_FILE_NAME).unlink()

    before = xml.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        _reregister(monkeypatch, base, install)
    assert xml.read_text(encoding="utf-8") == before


def test_explicit_recovery_record_wins(tmp_path: Path, monkeypatch) -> None:
    """A distinct recovery authorization carries its own pair, not the old XML."""
    old_config, old_data = _pair(tmp_path, "old", split=True)
    base = tmp_path / "service base"
    install = tmp_path / "install"
    install.mkdir()
    _write_job(install, old_config, old_data)
    recovered_config, recovered_data = _pair(tmp_path, "recovered", split=True)
    recovered_xml = _write_job(install, recovered_config, recovered_data)
    write_handoff(
        install / HANDOFF_FILE_NAME,
        UpgradeHandoff(
            config_home=str(recovered_config),
            data_home=str(recovered_data),
            profile_id=None,
            candidate_version=None,
            xml_path=str(recovered_xml),
            xml_sha256=file_sha256(recovered_xml),
            mode=MODE_RECOVERY,
        ),
    )
    _clear_env(monkeypatch)

    _reregister(monkeypatch, base, install)

    registered = _registered(recovered_xml)
    assert registered["QUANTIDE_CONFIG_HOME"] == str(recovered_config)
    assert registered["QUANTIDE_DATA_HOME"] == str(recovered_data)


def test_fresh_install_without_job_uses_default_roots(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    base.mkdir()
    install = tmp_path / "install"
    install.mkdir()
    _clear_env(monkeypatch)

    _reregister(monkeypatch, base, install)

    registered = _registered(install / "millionaire-service.xml")
    assert registered["QUANTIDE_CONFIG_HOME"] == str(base / "config")
    assert registered["QUANTIDE_DATA_HOME"] == str(base / "data")


def test_cross_pair_job_never_reaches_reregistration(tmp_path: Path, monkeypatch) -> None:
    """A cross-profile pair is refused at prepare, before any re-registration."""
    base = tmp_path / "service base"
    base.mkdir()
    config = base / "custom cfg"
    data = base / "custom data"
    config.mkdir()
    data.mkdir()
    initialize_v1_profile(config, data_home=data)
    other = base / "other"
    other.mkdir()
    initialize_v1_profile(other)
    install = tmp_path / "install"
    install.mkdir()
    xml = _write_job(install, config, other)
    _clear_env(monkeypatch)
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    with pytest.raises(windows_upgrade.UpgradeRefused) as caught:
        windows_upgrade.prepare_upgrade(service_xml=xml, candidate_python=os.sys.executable)
    assert caught.value.code == "PROFILE_AMBIGUOUS"
    assert not (install / HANDOFF_FILE_NAME).exists()


def test_inno_template_passes_the_handoff_interface() -> None:
    """The real installer template must pass ``--handoff`` to ``prepare``."""
    text = ISS.read_text(encoding="utf-8")
    assert "GetHandoffPath" in text
    assert "--handoff" in text
    # The preflight prepares with the candidate runtime and the handoff target.
    prepare = text[text.index("prepare --service-xml") :]
    assert "--candidate-python" in prepare
    assert "--handoff" in prepare
    # The handoff target lives beside the WinSW job, in {app}.
    assert "millionaire-upgrade-handoff.json" in text
