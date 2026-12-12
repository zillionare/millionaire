"""The macOS package ships the same archive and installs it for the current user."""

import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import build_installer, verify_installer

DARWIN_ONLY = unittest.skipUnless(sys.platform == "darwin", "macOS installer tooling")


def _fake_payload(root: Path) -> tuple[Path, Path]:
    payload = root / "payload"
    payload.mkdir()
    (payload / "millionaire").write_text("#!/bin/sh\n", encoding="utf-8")
    (payload / "VERSION").write_text("0.6.0", encoding="utf-8")
    return payload, root / "macos-payload" / "millionaire-0.6.0-macos-arm64.tar.gz"


def _fake_platform_root(root: Path) -> None:
    """Materialise the packaging scripts build_platform copies from."""
    packaging = root / "packaging"
    packaging.mkdir()
    for name in ("launcher.sh", "install.sh", "uninstall.sh"):
        (packaging / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts/wait_for_service.py").write_text("raise SystemExit(0)\n", encoding="utf-8")


class PackageBuildTests(unittest.TestCase):
    def test_package_build_carries_the_archive_beside_postinstall(self):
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
            self.assertEqual(pkgbuild[0], "pkgbuild")
            self.assertIn("--nopayload", pkgbuild)
            self.assertEqual(
                pkgbuild[pkgbuild.index("--identifier") + 1],
                "ai.quantide.millionaire.installer",
            )
            scripts = Path(pkgbuild[pkgbuild.index("--scripts") + 1])
            self.assertEqual((scripts / "payload.tar.gz").read_bytes(), tarball.read_bytes())
            self.assertTrue((scripts / "postinstall").stat().st_mode & 0o111)
            distribution = Path(productbuild[productbuild.index("--distribution") + 1]).read_text(
                encoding="utf-8"
            )
            self.assertIn('enable_currentUserHome="true"', distribution)
            self.assertIn('enable_localSystem="false"', distribution)
            self.assertEqual(output.read_bytes(), b"pkg")

    def test_distribution_runs_scripts_and_targets_arm64(self):
        distribution = build_installer._macos_distribution("0.6.0")
        self.assertIn('require-scripts="true"', distribution)
        self.assertIn('hostArchitectures="arm64"', distribution)
        self.assertIn("<title>Millionaire 0.6.0</title>", distribution)
        self.assertIn('onConclusion="none">component.pkg</pkg-ref>', distribution)

    def test_platform_build_emits_both_pkg_and_tarball(self):
        """The macOS target publishes a double-click package and the scripted archive."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = root / "payload"
            payload.mkdir()
            output = root / "installers"
            output.mkdir()
            recorded = {}
            _fake_platform_root(root)

            def fake_pkg(payload_arg, version, pkg_output, tarball):
                recorded["pkg"] = (payload_arg, version, pkg_output, tarball)

            with (
                patch.object(build_installer, "build_macos_pkg", fake_pkg),
                patch.object(build_installer, "PACKAGING", root / "packaging"),
                patch.object(build_installer, "ROOT", root),
                patch.object(build_installer.sys, "platform", "darwin"),
                patch.object(build_installer.platform, "machine", lambda: "arm64"),
            ):
                build_installer.build_platform(payload, "0.6.0", output)

            pkg_output = recorded["pkg"][2]
            tarball = recorded["pkg"][3]
            self.assertEqual(pkg_output.name, "millionaire-0.6.0-macos-arm64.pkg")
            self.assertEqual(tarball.name, "millionaire-0.6.0-macos-arm64.tar.gz")
            published = output / "millionaire-0.6.0-macos-arm64.tar.gz"
            self.assertTrue(published.is_file())
            with tarfile.open(published) as archive:
                self.assertTrue(any(name.endswith("/millionaire") for name in archive.getnames()))


class PackageRecognitionTests(unittest.TestCase):
    def test_port_probe_requires_successful_rebind(self):
        import errno

        with patch.object(verify_installer.socket, "socket") as factory, patch("time.sleep"):
            bind = factory.return_value.__enter__.return_value.bind
            busy = OSError(errno.EADDRINUSE, "busy")
            bind.side_effect = [busy, None, busy, PermissionError(errno.EACCES, "denied")]
            address = ("127.0.0.1", 8130)
            verify_installer._require_free_port(address, timeout=90)
            self.assertEqual(bind.call_count, 2)
            with self.assertRaises(OSError) as caught:
                verify_installer._require_free_port(address)
            self.assertEqual(caught.exception.errno, errno.EADDRINUSE)
            with self.assertRaises(PermissionError):
                verify_installer._require_free_port(address, timeout=90)

    def test_package_suffix_selects_the_package_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "candidate.pkg"
            with self.assertRaisesRegex(ValueError, "isolated home"):
                verify_installer.NativeInstallation(package, root)
            installation = verify_installer.NativeInstallation(
                package, root, home_root=root / "home"
            )
            self.assertTrue(installation.package)
            self.assertTrue((root / "home").is_dir())
            self.assertEqual(installation.environment["HOME"], str(root / "home"))
            self.assertNotIn("QUANTIDE_CONFIG_HOME", installation.environment)

    def test_reject_wrong_pair_before_installing(self):
        for names in [("a.pkg", "b.pkg"), ("a.pkg", "b.tar.gz"), ("a.tar.gz",)]:
            with self.subTest(names=names), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for name in names:
                    (root / name).touch()
                with (
                    patch.object(sys, "platform", "darwin"),
                    self.assertRaisesRegex(ValueError, "matching macOS"),
                ):
                    verify_installer._verified_artifacts(root, root)

    def test_reject_different_embedded_tarball(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ["a.pkg", "a.tar.gz"]:
                (root / name).write_bytes(b"original")
                (root / (name + ".sha256")).write_text(verify_installer._digest(root / name))

            def expand(command, *, check):
                self.assertEqual(command[:2], ["pkgutil", "--expand"])
                scripts = command[-1] / "component.pkg/Scripts"
                scripts.mkdir(parents=True)
                (scripts / "payload.tar.gz").write_bytes(b"different")

            with (
                patch.object(sys, "platform", "darwin"),
                patch.object(subprocess, "run", expand),
                self.assertRaisesRegex(ValueError, "different archive"),
            ):
                verify_installer._verified_artifacts(root, root)

    @DARWIN_ONLY
    def test_refuse_existing_menu_even_with_isolated_home(self):
        from types import SimpleNamespace

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=tmp)),
            patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=113)),
        ):
            agents = Path(tmp) / "Library/LaunchAgents"
            agents.mkdir(parents=True)
            (agents / "ai.quantide.millionaire.controller.plist").touch()
            with self.assertRaisesRegex(RuntimeError, "controller already registered"):
                verify_installer._check_macos_account()

    def test_tarball_is_not_a_package(self):
        installation = verify_installer.NativeInstallation(
            Path("/tmp/millionaire-0.6.0-macos-arm64.tar.gz"), Path("/tmp/work")
        )
        self.assertFalse(installation.package)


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


@DARWIN_ONLY
class RealInstallerTests(unittest.TestCase):
    def test_component_carries_the_byte_identical_archive(self):
        """Build a real component and prove the archive is inside the scripts bundle."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / "scripts"
            scripts.mkdir()
            archive = scripts / "payload.tar.gz"
            with tarfile.open(archive, "w:gz") as bundle:
                bundle.add(build_installer.PACKAGING, arcname="millionaire-0.6.0-macos-arm64")
            (scripts / "postinstall").write_bytes(
                (build_installer.PACKAGING / "macos/pkg-postinstall.sh").read_bytes()
            )
            (scripts / "postinstall").chmod(0o755)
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
                    "0.6.0",
                    str(component),
                ],
                check=True,
            )
            expanded = root / "expanded"
            subprocess.run(["pkgutil", "--expand", str(component), str(expanded)], check=True)
            self.assertEqual(
                (expanded / "Scripts/payload.tar.gz").read_bytes(), archive.read_bytes()
            )
            info = (expanded / "PackageInfo").read_text(encoding="utf-8")
            self.assertIn('identifier="ai.quantide.millionaire.installer"', info)
            self.assertIn('version="0.6.0"', info)

    def test_package_installs_for_the_current_user_through_the_archive_installer(self):
        """A real Installer run executes install.sh as this user, with a pinned profile."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = _build_installable_package(root)
            home = root / "home"
            home.mkdir()
            subprocess.run(
                ["installer", "-pkg", str(package), "-target", "CurrentUserHomeDirectory"],
                check=True,
                env={**os.environ, "HOME": str(home)},
            )
            recorded = (home / "install-ran.txt").read_text(encoding="utf-8")
            lines = dict(line.split("=", 1) for line in recorded.splitlines())
            self.assertNotEqual(
                lines["uid"], "0", "package must not route the archive installer through root"
            )
            self.assertEqual(lines["config"], str(home / ".config/millionaire"))

    def test_postinstall_refuses_to_install_as_root(self):
        """Running the postinstall as root is refused instead of installing system-wide."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shim = root / "shim"
            shim.mkdir()
            (shim / "id").write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
            (shim / "id").chmod(0o755)
            scripts = root / "scripts"
            scripts.mkdir()
            (scripts / "payload.tar.gz").write_bytes(b"unused")
            postinstall = scripts / "postinstall"
            postinstall.write_bytes(
                (build_installer.PACKAGING / "macos/pkg-postinstall.sh").read_bytes()
            )
            postinstall.chmod(0o755)
            result = subprocess.run(
                ["sh", str(postinstall)],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PATH": f"{shim}:{os.environ['PATH']}",
                    "HOME": str(root),
                },
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("current user only", result.stderr)


if __name__ == "__main__":
    unittest.main()
