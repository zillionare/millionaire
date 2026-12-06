"""Registration must persist exactly the recovery roots it claims to support.

Two reviewer counterexamples are pinned here:

* a systemd unit whose service base contains a space used to emit an unquoted
  ``ReadWritePaths`` line, splitting ``<base>`` into bogus ``.../service`` and
  ``base`` entries. The writable list must be serialized so the parsed entries
  are exactly the service base and ``/run/<name>`` -- never a widened parent.
* ``registration_supported`` returned ``True`` on Windows while
  ``_install_windows`` still wrote ``<service-home>/config|data``. The precheck
  and the real WinSW XML must share one contract, and an unsupported target must
  be refused before the manager is called.

Both are checked by parsing the real generated text (directives / XML), never by
substring containment. Only fake OS runners and temporary prefixes are used.
"""

from __future__ import annotations

import os
import shlex
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from quantide.service import host_service


def _unit_directives(text: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line or line.startswith(("#", "[")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        directives.setdefault(key, []).append(value)
    return directives


def _systemd_install(monkeypatch, tmp_path, *, base: Path, config: Path, data: Path):
    rendered = tmp_path / "generated.service"

    @contextmanager
    def capture_unit(destination):
        assert Path(destination).parent == Path("/etc/systemd/system")
        yield rendered

    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))
    with (
        patch.object(host_service, "atomic_path", capture_unit),
        patch.object(host_service, "_run") as manager,
    ):
        host_service._install_systemd()
    return rendered.read_text(), manager


@pytest.mark.skipif(os.name == "nt", reason="systemd unit tests require POSIX paths")
@pytest.mark.parametrize("split", [False, True], ids=["same-root", "split-roots"])
def test_systemd_readwrite_paths_parse_to_controlled_entries(
    tmp_path: Path, monkeypatch, split: bool
) -> None:
    base = tmp_path / "service base"
    recovery = base / "recovered profile"
    config = recovery / "config"
    data = recovery / "data" if split else config
    config.mkdir(parents=True)
    data.mkdir(exist_ok=True)

    unit, _manager = _systemd_install(monkeypatch, tmp_path, base=base, config=config, data=data)
    directives = _unit_directives(unit)

    # Parsed writable entries are exactly the controlled base and runtime dir.
    writable = shlex.split(directives["ReadWritePaths"][-1])
    assert writable == [str(base), f"/run/{host_service.SERVICE_NAME}"]
    # No split fragment and no widened parent (the tmp_path root).
    assert ".../service" not in writable and "base" not in writable
    assert str(tmp_path) not in writable

    # Environment assignments parse back to the exact roots.
    env = {}
    for raw in directives["Environment"]:
        token = shlex.split(raw)
        assert len(token) == 1, raw
        name, _, value = token[0].partition("=")
        env[name] = value
    assert env["QUANTIDE_CONFIG_HOME"] == str(config)
    assert env["QUANTIDE_DATA_HOME"] == str(data)


def _windows_install(monkeypatch, tmp_path, *, base: Path, config: Path, data: Path):
    install = tmp_path / "install"
    install.mkdir()
    fake_sys = SimpleNamespace(platform="win32", executable=host_service.sys.executable)
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))
    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=install),
        patch.object(host_service, "_run") as manager,
    ):
        manager.return_value.returncode = 0
        host_service._install_windows()
    return install / "millionaire-service.xml", manager


def _xml_env(xml: Path) -> dict[str, str]:
    root = ET.parse(xml).getroot()
    return {
        element.get("name"): element.get("value")
        for element in root.findall("env")
        if element.get("name")
    }


@pytest.mark.parametrize("split", [False, True], ids=["same-root", "split-roots"])
def test_windows_xml_persists_the_supported_recovery_roots(
    tmp_path: Path, monkeypatch, split: bool
) -> None:
    base = tmp_path / "service base"
    recovery = base / "recovered profile"
    config = recovery / "config"
    data = recovery / "data" if split else config
    config.mkdir(parents=True)
    data.mkdir(exist_ok=True)

    xml, manager = _windows_install(monkeypatch, tmp_path, base=base, config=config, data=data)

    env = _xml_env(xml)
    # The XML carries the recovered roots, not <service-home>/config|data.
    assert env["QUANTIDE_CONFIG_HOME"] == str(config)
    assert env["QUANTIDE_DATA_HOME"] == str(data)
    assert env["QUANTIDE_CONFIG_HOME"] != str(base / "config")
    manager.assert_called()


def test_windows_unsupported_target_is_refused_before_manager(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    base.mkdir()
    config = base / "config"
    config.mkdir()
    # A recovery copy outside the service-owned base cannot be served safely.
    data = tmp_path / "outside-recovery-data"
    data.mkdir()

    install = tmp_path / "install"
    install.mkdir()
    fake_sys = SimpleNamespace(platform="win32", executable=host_service.sys.executable)
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))
    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=install),
        patch.object(host_service, "_run") as manager,
    ):
        with pytest.raises(ValueError):
            host_service._install_windows()
        manager.assert_not_called()
        assert not (install / "millionaire-service.xml").exists()
        assert host_service.registration_supported(config, data) is False
        assert host_service.registration_supported(config, config) is True


def test_windows_default_layout_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    base.mkdir()
    install = tmp_path / "install"
    install.mkdir()
    fake_sys = SimpleNamespace(platform="win32", executable=host_service.sys.executable)
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)
    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=install),
        patch.object(host_service, "_run") as manager,
    ):
        manager.return_value.returncode = 0
        host_service._install_windows()

    env = _xml_env(install / "millionaire-service.xml")
    assert env["QUANTIDE_CONFIG_HOME"] == str(base / "config")
    assert env["QUANTIDE_DATA_HOME"] == str(base / "data")
