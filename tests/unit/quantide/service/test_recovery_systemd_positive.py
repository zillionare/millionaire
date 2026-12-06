"""A systemd unit persists the exact recovery roots it can safely serve.

The reviewer's red test proves a profile outside the writable service base is
refused before the unit is written or the manager is called. These cases cover
the other half of the contract: when the recovery roots *do* live under the
service base, the unit must carry them verbatim (including spaces) and keep the
default production layout unchanged. No real service manager is invoked.
"""

from __future__ import annotations

import os
import shlex
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from quantide.service import host_service

pytestmark = pytest.mark.skipif(os.name == "nt", reason="systemd unit tests require POSIX paths")


def _capture(tmp_path: Path):
    rendered = tmp_path / "generated.service"

    @contextmanager
    def capture_unit(destination):
        assert Path(destination).parent == Path("/etc/systemd/system")
        yield rendered

    return rendered, capture_unit


def _install(monkeypatch, tmp_path, *, config: Path, data: Path, base: Path):
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))
    rendered, capture_unit = _capture(tmp_path)
    with (
        patch.object(host_service, "atomic_path", capture_unit),
        patch.object(host_service, "_run") as manager,
    ):
        host_service._install_systemd()
    return rendered.read_text(), manager


def _unit_directives(text: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line or line.startswith(("#", "[")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        directives.setdefault(key, []).append(value)
    return directives


@pytest.mark.parametrize("split", [False, True], ids=["same-root", "split-roots"])
def test_recovery_roots_under_service_base_are_persisted(
    tmp_path: Path, monkeypatch, split: bool
) -> None:
    base = tmp_path / "service base"
    recovery = base / "recovered profile"
    config = recovery / "config"
    data = recovery / "data" if split else config
    config.mkdir(parents=True)
    data.mkdir(exist_ok=True)

    unit, manager = _install(monkeypatch, tmp_path, config=config, data=data, base=base)

    # Values with spaces are quoted as a single assignment and stay verbatim.
    assert f'Environment="QUANTIDE_CONFIG_HOME={config}"' in unit
    assert f'Environment="QUANTIDE_DATA_HOME={data}"' in unit
    # The writable list parses to exactly the controlled base and runtime dir,
    # so a spaced base is never split into bogus entries.
    writable = shlex.split(_unit_directives(unit)["ReadWritePaths"][-1])
    assert writable == [str(base), f"/run/{host_service.SERVICE_NAME}"]
    assert "ProtectSystem=strict" in unit and "ProtectHome=true" in unit
    manager.assert_any_call(["systemctl", "daemon-reload"])
    manager.assert_any_call(["systemctl", "enable", host_service.SERVICE_NAME])


def test_default_production_layout_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MILLIONAIRE_SERVICE_HOME", raising=False)
    monkeypatch.delenv("QUANTIDE_CONFIG_HOME", raising=False)
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)

    rendered, capture_unit = _capture(tmp_path)
    with (
        patch.object(host_service, "atomic_path", capture_unit),
        patch.object(host_service, "_run"),
    ):
        host_service._install_systemd()

    unit = rendered.read_text()
    assert "Environment=QUANTIDE_CONFIG_HOME=/var/lib/millionaire/config" in unit
    assert "Environment=QUANTIDE_DATA_HOME=/var/lib/millionaire/data" in unit
    assert "ReadWritePaths=/var/lib/millionaire /run/millionaire" in unit


def test_unsafe_recovery_root_is_refused_before_registration(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "service base"
    config = base / "config"
    config.mkdir(parents=True)
    # A recovery copy outside the writable base cannot be served safely.
    data = tmp_path / "outside-recovery-data"
    data.mkdir()
    monkeypatch.setenv("MILLIONAIRE_SERVICE_HOME", str(base))
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))

    rendered, capture_unit = _capture(tmp_path)
    with (
        patch.object(host_service, "atomic_path", capture_unit),
        patch.object(host_service, "_run") as manager,
    ):
        with pytest.raises(ValueError):
            host_service._install_systemd()

    assert not rendered.exists()
    manager.assert_not_called()

    # The installer's pre-check mirrors the unit's rule on Linux: a root under
    # the base is supported, one outside it is refused before any switch/start.
    from types import SimpleNamespace

    linux = SimpleNamespace(platform="linux", executable=host_service.sys.executable)
    with patch.object(host_service, "sys", linux):
        assert host_service.registration_supported(config, data) is False
        assert host_service.registration_supported(config, config) is True
