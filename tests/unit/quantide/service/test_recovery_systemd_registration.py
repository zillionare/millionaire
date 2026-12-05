"""An old service must not be registered against the migrated profile."""

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from quantide.service import host_service


@pytest.mark.parametrize("split", [False, True], ids=["same-root", "split-roots"])
def test_systemd_recovery_roots_are_persisted_or_refused(tmp_path, monkeypatch, split):
    recovery = tmp_path / "recovered profile"
    config = recovery / "config"
    data = recovery / "data" if split else config
    config.mkdir(parents=True)
    data.mkdir(exist_ok=True)
    monkeypatch.setenv("QUANTIDE_CONFIG_HOME", str(config))
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data))
    rendered = tmp_path / "generated.service"

    @contextmanager
    def capture_unit(destination):
        assert Path(destination).parent == Path("/etc/systemd/system")
        yield rendered

    with (
        patch.object(host_service, "atomic_path", capture_unit),
        patch.object(host_service, "_run") as manager,
    ):
        try:
            host_service._install_systemd()
        except ValueError:
            # An unsafe location may be refused, but only before registration.
            assert not rendered.exists()
            manager.assert_not_called()
            return
    unit = rendered.read_text()
    for name, root in (("QUANTIDE_CONFIG_HOME", config), ("QUANTIDE_DATA_HOME", data)):
        assert f"{name}={root}" in unit, f"registration lost {name}"
