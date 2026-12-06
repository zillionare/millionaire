"""macOS launchd jobs use the bundled service launcher when it is installed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quantide.service import host_service


def test_launchd_uses_bundled_service_launcher(tmp_path: Path) -> None:
    launcher = tmp_path / "MillionaireService.app/Contents/MacOS"
    launcher.mkdir(parents=True)
    executable = launcher / "MillionaireService"
    executable.write_text("", encoding="utf-8")
    fake_sys = SimpleNamespace(platform="darwin", executable="/runtime/python3.13")

    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=tmp_path),
    ):
        assert host_service.service_launcher() == executable
        assert host_service._launchd_program() == [
            str(executable),
            "-m",
            "quantide.cli",
        ]


def test_launchd_falls_back_to_the_runtime_interpreter(tmp_path: Path) -> None:
    fake_sys = SimpleNamespace(platform="darwin", executable="/runtime/python3.13")

    with (
        patch.object(host_service, "sys", fake_sys),
        patch.object(host_service, "install_root", return_value=tmp_path),
    ):
        assert host_service.service_launcher() is None
        assert host_service._launchd_program() == [
            "/runtime/python3.13",
            "-m",
            "quantide.cli",
        ]


def _install_tree(root: Path) -> Path:
    """Create <root>/runtime and <root>/MillionaireService.app/Contents/MacOS."""
    (root / "runtime" / "bin").mkdir(parents=True)
    (root / "runtime" / "python3.13").write_text("", encoding="utf-8")
    macos = root / "MillionaireService.app" / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    launcher = macos / "MillionaireService"
    launcher.write_text("", encoding="utf-8")
    return launcher


def _fake_sys(executable: Path, prefix: Path) -> SimpleNamespace:
    return SimpleNamespace(platform="darwin", executable=str(executable), prefix=str(prefix))


def test_install_root_resolves_the_bundle_parent_from_the_service_executable(
    tmp_path: Path,
) -> None:
    launcher = _install_tree(tmp_path / "install")
    fake_sys = _fake_sys(launcher, tmp_path / "install" / "runtime" / "bin")

    with patch.object(host_service, "sys", fake_sys):
        assert host_service.install_root() == tmp_path / "install"


def test_install_root_keeps_the_install_symlink_when_the_runtime_is_a_link(
    tmp_path: Path,
) -> None:
    real = tmp_path / "versions" / "0.3.1.abc"
    launcher = _install_tree(real)
    current = tmp_path / "current"
    current.symlink_to(real)
    fake_sys = _fake_sys(current / launcher.relative_to(real), current / "runtime")

    with patch.object(host_service, "sys", fake_sys):
        assert host_service.install_root() == current


def test_install_root_does_not_resolve_a_symlinked_runtime_prefix(tmp_path: Path) -> None:
    real = tmp_path / "versions" / "0.3.1.xyz"
    _install_tree(real)
    current = tmp_path / "current"
    current.symlink_to(real)
    fake_sys = _fake_sys(real / "runtime" / "python3.13", current / "runtime")

    with patch.object(host_service, "sys", fake_sys):
        assert host_service.install_root() == current


def test_install_root_still_resolves_unbundled_interpreter_prefixes(tmp_path: Path) -> None:
    venv = tmp_path / "project" / ".venv"
    (venv / "bin").mkdir(parents=True)
    fake_sys = _fake_sys(venv / "bin" / "python3.13", venv)

    with patch.object(host_service, "sys", fake_sys):
        assert host_service.install_root() == tmp_path / "project"
