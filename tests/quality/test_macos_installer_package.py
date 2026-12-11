"""The macOS package ships the same archive and installs it for the current user."""

import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import build_installer, verify_installer

DARWIN = pytest.mark.skipif(sys.platform != "darwin", reason="macOS installer tooling")


def _fake_payload(root: Path) -> tuple[Path, Path]:
    payload = root / "payload"
    payload.mkdir()
    (payload / "millionaire").write_text("#!/bin/sh\n", encoding="utf-8")
    (payload / "VERSION").write_text("0.6.0", encoding="utf-8")
    return payload, root / "macos-payload" / "millionaire-0.6.0-macos-arm64.tar.gz"


def test_macos_pkg_wraps_the_archive_in_the_scripts_directory():
    """The package build gets no payload; the archive rides beside postinstall."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        payload, tarball = _fake_payload(root)
        tarball.parent.mkdir()
        with tarfile.open(tarball, "w:gz") as archive:
            archive.add(payload, arcname="millionaire-0.6.0-macos-arm64")
        commands = []
        output = root / "out/millionaire-0.6.0-macos-arm64.pkg"
        output.parent.mkdir()

        def fake_run(*command, **_kwargs):
            commands.append([str(part) for part in command])
            Path(command[-1]).write_bytes(b"pkg")

        with patch.object(build_installer, "run", fake_run):
            build_installer.build_macos_pkg(payload, "0.6.0", output, tarball)

        pkgbuild, productbuild = commands
        assert pkgbuild[0] == "pkgbuild"
        assert "--nopayload" in pkgbuild
        assert pkgbuild[pkgbuild.index("--identifier") + 1] == "ai.quantide.millionaire.installer"
        scripts = Path(pkgbuild[pkgbuild.index("--scripts") + 1])
        assert (scripts / "payload.tar.gz").read_bytes() == tarball.read_bytes()
        assert (scripts / "postinstall").stat().st_mode & 0o111
        distribution = Path(productbuild[productbuild.index("--distribution") + 1]).read_text()
        assert 'enable_currentUserHome="true"' in distribution
        assert 'enable_localSystem="false"' in distribution
        assert output.read_bytes() == b"pkg"


def test_macos_pkg_distribution_runs_scripts_and_targets_arm64():
    distribution = build_installer._macos_distribution("0.6.0")
    assert 'require-scripts="true"' in distribution
    assert 'hostArchitectures="arm64"' in distribution
    assert "<title>Millionaire 0.6.0</title>" in distribution
    assert 'onConclusion="none">component.pkg</pkg-ref>' in distribution


def test_macos_platform_build_emits_both_pkg_and_tarball(monkeypatch):
    """The macOS target publishes a double-click package and the scripted archive."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        payload = root / "payload"
        payload.mkdir()
        output = root / "installers"
        output.mkdir()
        recorded = {}

        def fake_pkg(payload_arg, version, pkg_output, tarball):
            recorded["pkg"] = (payload_arg, version, pkg_output, tarball)

        monkeypatch.setattr(build_installer, "build_macos_pkg", fake_pkg)
        monkeypatch.setattr(build_installer.sys, "platform", "darwin")
        monkeypatch.setattr(build_installer.platform, "machine", lambda: "arm64")
        monkeypatch.setattr(build_installer, "PACKAGING", root / "packaging")
        (root / "packaging").mkdir()
        (root / "packaging/launcher.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (root / "packaging/install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (root / "packaging/uninstall.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (root / "scripts").mkdir()
        (root / "scripts/wait_for_service.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        monkeypatch.setattr(build_installer, "ROOT", root)

        build_installer.build_platform(payload, "0.6.0", output)

        pkg_output = recorded["pkg"][2]
        tarball = recorded["pkg"][3]
        assert pkg_output.name == "millionaire-0.6.0-macos-arm64.pkg"
        assert tarball.name == "millionaire-0.6.0-macos-arm64.tar.gz"
        assert (output / "millionaire-0.6.0-macos-arm64.tar.gz").is_file()
        with tarfile.open(output / "millionaire-0.6.0-macos-arm64.tar.gz") as archive:
            assert any(name.endswith("/millionaire") for name in archive.getnames())


def test_package_installation_is_recognised_by_the_pkg_suffix():
    installation = verify_installer.NativeInstallation(
        Path("/tmp/millionaire-0.6.0-macos-arm64.pkg"),
        Path("/tmp/work"),
        home_root=Path("/tmp/home"),
    )
    assert installation.package
    assert installation.environment["HOME"] == "/tmp/home"


def test_tarball_installation_is_not_treated_as_a_package():
    installation = verify_installer.NativeInstallation(
        Path("/tmp/millionaire-0.6.0-macos-arm64.tar.gz"), Path("/tmp/work")
    )
    assert not installation.package


@DARWIN
def test_package_scripts_are_valid_and_carry_the_archive(tmp_path):
    """Build a real component and prove the archive is inside the scripts bundle."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    archive = scripts / "payload.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(build_installer.PACKAGING, arcname="millionaire-0.6.0-macos-arm64")
    (scripts / "postinstall").write_bytes(
        (build_installer.PACKAGING / "macos/pkg-postinstall.sh").read_bytes()
    )
    (scripts / "postinstall").chmod(0o755)
    component = tmp_path / "component.pkg"
    subprocess.run(
        [
            "pkgbuild",
            "--nopayload",
            "--scripts",
            str(scripts),
            "--identifier",
            "ai.quantide.millionaire.installer",
            "--version",
            "0.6.0",
            str(component),
        ],
        check=True,
    )
    expanded = tmp_path / "expanded"
    subprocess.run(["pkgutil", "--expand", str(component), str(expanded)], check=True)
    assert (expanded / "Scripts/payload.tar.gz").read_bytes() == archive.read_bytes()
    info = (expanded / "PackageInfo").read_text(encoding="utf-8")
    assert 'identifier="ai.quantide.millionaire.installer"' in info
    assert 'version="0.6.0"' in info


def _build_installable_package(root: Path, version: str = "0.6.0") -> Path:
    """Build the real distribution around a payload that records how it ran."""
    payload = root / "payload-dir"
    (payload / "millionaire-0.6.0-macos-arm64").mkdir(parents=True)
    installer = payload / "millionaire-0.6.0-macos-arm64/install.sh"
    installer.write_text(
        "#!/bin/sh\n"
        'printf "uid=%s\\n" "$(id -u)" > "$HOME/install-ran.txt"\n'
        'printf "config=%s\\n" "${QUANTIDE_CONFIG_HOME:-unset}" >> "$HOME/install-ran.txt"\n',
        encoding="utf-8",
    )
    installer.chmod(0o755)
    archive = root / "payload.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(
            payload / "millionaire-0.6.0-macos-arm64", arcname="millionaire-0.6.0-macos-arm64"
        )
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "postinstall").write_bytes(
        (build_installer.PACKAGING / "macos/pkg-postinstall.sh").read_bytes()
    )
    (scripts / "postinstall").chmod(0o755)
    (scripts / "payload.tar.gz").write_bytes(archive.read_bytes())
    component = root / "component.pkg"
    subprocess.run(
        [
            "pkgbuild",
            "--nopayload",
            "--scripts",
            str(scripts),
            "--identifier",
            "ai.quantide.millionaire.installer",
            "--version",
            version,
            str(component),
        ],
        check=True,
    )
    distribution = root / "distribution.xml"
    distribution.write_text(build_installer._macos_distribution(version), encoding="utf-8")
    package = root / "millionaire-0.6.0-macos-arm64.pkg"
    subprocess.run(
        [
            "productbuild",
            "--distribution",
            str(distribution),
            "--package-path",
            str(root),
            str(package),
        ],
        check=True,
    )
    return package


@DARWIN
def test_package_installs_for_the_current_user_through_the_archive_installer(tmp_path):
    """A real Installer run executes install.sh as this user, with a pinned profile."""
    package = _build_installable_package(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(
        ["installer", "-pkg", str(package), "-target", "CurrentUserHomeDirectory"],
        check=True,
        env={**os.environ, "HOME": str(home)},
    )
    recorded = (home / "install-ran.txt").read_text(encoding="utf-8")
    lines = dict(line.split("=", 1) for line in recorded.splitlines())
    assert lines["uid"] != "0", "package must not route the archive installer through root"
    assert lines["config"] == str(home / ".config/millionaire")


@DARWIN
def test_package_postinstall_refuses_to_install_as_root(tmp_path):
    """Running the postinstall as root is refused instead of installing system-wide."""
    work = tmp_path / "shim"
    work.mkdir()
    (work / "id").write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
    (work / "id").chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "payload.tar.gz").write_bytes(b"unused")
    postinstall = scripts / "postinstall"
    postinstall.write_bytes((build_installer.PACKAGING / "macos/pkg-postinstall.sh").read_bytes())
    postinstall.chmod(0o755)
    result = subprocess.run(
        ["sh", str(postinstall)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{work}:{os.environ['PATH']}", "HOME": str(tmp_path)},
    )
    assert result.returncode == 1
    assert "current user only" in result.stderr
