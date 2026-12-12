"""Install the built artifact and exercise the native service lifecycle."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from scripts.artifact_paths import artifact_root, external_path


def run(command, environment):
    """Retain installer and service output in the CI log."""
    subprocess.run(list(map(str, command)), check=True, env=environment, timeout=120)


def health(previous_pid=None, expected=None, *, url=None, timeout=120.0):
    """Wait for a strictly healthy service, optionally requiring a new process.

    The default expectation comes from this program's version definitions. The
    installer passes an expectation read from the installed artifact itself, so
    a response cannot define its own acceptance criteria.
    """
    from quantide.service.health_acceptance import HealthExpectation, wait_for_health

    if expected is None:
        expected = HealthExpectation.from_current()
    return wait_for_health(
        url or "http://127.0.0.1:8130/api/health",
        expected,
        previous_pid=previous_pid,
        timeout=timeout,
    )


def legacy_health(previous_pid=None, *, url=None, timeout=45.0):
    """Preserve the port-only contract used by tray/menu lifetime checks."""
    import time
    import urllib.request

    target = url or "http://127.0.0.1:8130/api/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(target, timeout=1) as response:
                payload = json.load(response)
            if payload["pid"] != previous_pid:
                return payload
        except (OSError, ValueError):
            pass
        time.sleep(0.2)
    raise RuntimeError("Native service did not become healthy")


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_checksum(artifact):
    """Never install an artifact that differs from its published checksum."""
    expected = artifact.with_name(artifact.name + ".sha256").read_text(encoding="utf-8").split()[0]
    if _digest(artifact) != expected:
        raise ValueError("Installer checksum mismatch")


def _verified_artifacts(directory, work):
    """Check the entire set before the first installation changes the machine."""
    extensions = (".tar.gz", ".pkg", ".deb", ".exe")
    artifacts = sorted(p for p in directory.iterdir() if p.name.endswith(extensions))
    if sys.platform == "darwin":
        if (
            len(artifacts) != 2
            or artifacts[0].suffix != ".pkg"
            or (artifacts[0].with_suffix(".tar.gz") != artifacts[1])
        ):
            raise ValueError("Expected a matching macOS .pkg and .tar.gz pair")
    elif len(artifacts) != 1 or artifacts[0].suffix != (".exe" if os.name == "nt" else ".deb"):
        raise ValueError("Expected one native installer for this platform")
    for artifact in artifacts:
        verify_checksum(artifact)
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            expanded = Path(tmp) / "expanded"
            subprocess.run(["pkgutil", "--expand", artifacts[0], expanded], check=True)
            embedded = expanded / "component.pkg/Scripts/payload.tar.gz"
            if _digest(embedded) != _digest(artifacts[1]):
                raise ValueError("The macOS package embeds a different archive")
    return artifacts


class NativeInstallation:
    """Platform-specific installer commands with one shared acceptance contract."""

    def __init__(self, artifact, directory, *, home_root=None):
        self.artifact = artifact.resolve()
        self.directory = directory
        self.home_root = Path(home_root) if home_root is not None else None
        if os.name == "nt":
            service_home = directory / "service-data"
            config_home = service_home / "config"
            data_home = service_home / "data"
        elif sys.platform == "darwin":
            service_home = directory / "service-data"
            config_home = directory / "config"
            data_home = directory / "data"
        else:
            service_home = Path("/var/lib/millionaire")
            config_home = service_home / "config"
            data_home = service_home / "data"
        self.environment = {
            **os.environ,
            "MILLIONAIRE_SERVICE_NAME": "millionaire-ci",
            "MILLIONAIRE_SERVICE_HOME": str(service_home),
            "MILLIONAIRE_INSTALL_ROOT": str(directory / "installed"),
            "MILLIONAIRE_BIN_DIR": str(directory / "bin"),
            "MILLIONAIRE_APPLICATIONS_DIR": str(directory / "Applications"),
            "QUANTIDE_CONFIG_HOME": str(config_home),
            "QUANTIDE_DATA_HOME": str(data_home),
        }
        if self.package:
            self._prepare_package_home(directory)
        else:
            self.config = config_home
        self.python = None
        self.source = directory / "extracted"

    def _prepare_package_home(self, directory):
        if self.home_root != directory / "home":
            raise ValueError("Package verification requires an isolated home")
        self.home_root.mkdir(mode=0o700)
        self.environment["HOME"] = str(self.home_root)
        self.config = self.home_root / ".config/millionaire"
        for name in (
            "MILLIONAIRE_SERVICE_NAME",
            "MILLIONAIRE_INSTALL_ROOT",
            "MILLIONAIRE_BIN_DIR",
            "MILLIONAIRE_APPLICATIONS_DIR",
            "MILLIONAIRE_SERVICE_HOME",
            "QUANTIDE_CONFIG_HOME",
            "QUANTIDE_DATA_HOME",
            "XDG_CONFIG_HOME",
        ):
            self.environment.pop(name, None)

    @property
    def package(self):
        """Whether this artifact is a double-click macOS installer package."""
        return self.artifact.suffix == ".pkg"

    def install(self):
        """Install or upgrade, using the exact same distributable twice."""
        if sys.platform == "darwin" and self.package:
            # Installer starts postinstall in a fixed environment: only HOME is
            # taken from the caller, so verify against the real defaults rather
            # than the env overrides used for the scripted archive.
            run(
                ["installer", "-pkg", self.artifact, "-target", "CurrentUserHomeDirectory"],
                self.environment,
            )
            self.python = self.home_root / ".local/share/millionaire/current/runtime/bin/python3.13"
            return
        if sys.platform == "darwin":
            if not self.source.exists():
                self.source.mkdir()
                with tarfile.open(self.artifact) as archive:
                    archive.extractall(self.source, filter="data")
            script = next(self.source.glob("*/install.sh"))
            run(["sh", script], self.environment)
            self.python = self.directory / "installed/current/runtime/bin/python3.13"
        elif os.name == "nt":
            run(
                [
                    self.artifact,
                    "/VERYSILENT",
                    "/SUPPRESSMSGBOXES",
                    "/NORESTART",
                    f"/DIR={self.directory / 'installed'}",
                    f"/LOG={self.directory / 'setup.log'}",
                ],
                self.environment,
            )
            self.python = self.directory / "installed/runtime/python.exe"
            self.config = self.directory / "service-data/config"
        else:
            run(["dpkg", "-i", self.artifact], self.environment)
            self.python = Path("/opt/millionaire/runtime/bin/python3.13")
            self.config = Path("/var/lib/millionaire/config")

    def command(self):
        """Exercise the public symlink, not just the internal runtime executable."""
        if os.name == "nt":
            return [self.python, "-m", "quantide.cli"]
        if sys.platform == "darwin":
            if self.package:
                return [self.home_root / ".local/bin/millionaire"]
            return [self.directory / "bin/millionaire"]
        return [Path("/usr/bin/millionaire")]

    def expected_health(self):
        """Read acceptance versions from the installed artifact, not the response."""
        from quantide.service.health_acceptance import HealthExpectation

        if self.python is None or not self.python.exists():
            return HealthExpectation.from_current()
        probe = (
            "import json; from dataclasses import asdict; "
            "from quantide.service.health_acceptance import HealthExpectation; "
            "print(json.dumps(asdict(HealthExpectation.from_current())))"
        )
        output = subprocess.check_output(
            [str(self.python), "-c", probe],
            env=self.environment,
            text=True,
            timeout=60,
        )
        return HealthExpectation(**json.loads(output))

    def service(self, action):
        run([*self.command(), "service", action], self.environment)

    def uninstall(self):
        """Default uninstall retains data; test cleanup is explicitly separate."""
        if os.name == "nt":
            run(
                [
                    self.directory / "installed/unins000.exe",
                    "/VERYSILENT",
                    "/SUPPRESSMSGBOXES",
                    "/NORESTART",
                ],
                self.environment,
            )
        elif sys.platform == "darwin":
            if self.package:
                run(
                    ["sh", self.home_root / ".local/share/millionaire/uninstall.sh"],
                    self.environment,
                )
            else:
                # End users may run the archive's script from their extraction folder.
                run(["sh", next(self.source.glob("*/uninstall.sh"))], self.environment)
        else:
            run(["dpkg", "--remove", "millionaire"], self.environment)


def _check_macos_account():
    """HOME cannot isolate a launchd domain or a running menu application."""
    import pwd

    uid = os.getuid()
    account = Path(pwd.getpwuid(uid).pw_dir)
    for label in ("ai.quantide.millionaire", "ai.quantide.millionaire.controller"):
        agent = account / "Library/LaunchAgents" / f"{label}.plist"
        job = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True)
        if agent.exists() or agent.is_symlink() or job.returncode == 0:
            raise RuntimeError(f"{label} already registered; use a clean macOS test account")


def _require_free_port(address, *, timeout=0.0):
    """Allow the previous installer's TCP connections to leave TIME_WAIT."""
    import errno
    import time

    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.socket() as probe:
                probe.bind(address)
            return
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE or time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def verify(installation):
    """Assert persistence and recovery, rather than only successful installer exits."""
    # Only the second macOS pass follows a verified uninstall. Never bypass bind.
    after_package = sys.platform == "darwin" and not installation.package
    _require_free_port(("127.0.0.1", 8130), timeout=90 if after_package else 0)
    if sys.platform == "darwin" and installation.package:
        _check_macos_account()
    installation.install()
    expected = installation.expected_health()
    first = health(expected=expected)
    run([*installation.command(), "--help"], installation.environment)
    controller = subprocess.check_output(
        [str(installation.python), str(Path(__file__).with_name("verify_controller.py"))],
        env=installation.environment,
        text=True,
        timeout=180,
    )
    marker = installation.config / "installation-persistence.txt"
    marker.write_text("must survive restart, upgrade and default uninstall", encoding="utf-8")
    extension = installation.config / "extensions/quote_provider.py"
    extension.parent.mkdir(exist_ok=True)
    extension.write_text("# retained user extension\n", encoding="utf-8")
    installation.service("stop")
    installation.service("start")
    restarted = health(first["pid"], expected=expected)
    if os.name == "nt":
        run(["taskkill", "/PID", str(restarted["pid"]), "/F"], installation.environment)
    else:
        import signal

        os.kill(restarted["pid"], signal.SIGKILL)
    recovered = health(restarted["pid"], expected=expected)
    installation.install()
    expected = installation.expected_health()
    upgraded = health(recovered["pid"], expected=expected)
    assert marker.read_text(encoding="utf-8").startswith("must survive")
    installation.uninstall()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", 8130)) != 0, "Service still listens after uninstall"
    assert marker.exists(), "Default uninstall deleted persistent user data"
    assert extension.read_text(encoding="utf-8") == "# retained user extension\n"
    return {
        "platform": platform.platform(),
        "architecture": platform.machine(),
        "installer_sha256": hashlib.sha256(installation.artifact.read_bytes()).hexdigest(),
        "controller": json.loads(controller),
        "fresh": first,
        "restart": restarted,
        "crash_recovery": recovered,
        "upgrade": upgraded,
        "data_retained_on_uninstall": True,
        "extension_retained_on_upgrade_uninstall": True,
    }


def _verify_one(artifact, work, evidence):
    """Run one installer's full lifecycle in its own isolated directory."""
    verify_checksum(artifact)
    temporary = tempfile.mkdtemp(prefix="millionaire-installer-", dir=work)
    try:
        installation = NativeInstallation(
            artifact,
            Path(temporary),
            home_root=Path(temporary) / "home" if artifact.suffix == ".pkg" else None,
        )
        try:
            result = verify(installation)
            (evidence / f"{artifact.name}.verified.json").write_text(
                json.dumps(result, indent=2), encoding="utf-8"
            )
        finally:
            for log in Path(temporary).rglob("*.log"):
                shutil.copy2(log, evidence / log.name)
            if os.name == "nt" and (Path(temporary) / "installed/unins000.exe").exists():
                installation.uninstall()
            if installation.python is not None and installation.python.exists():
                if sys.platform == "darwin":
                    subprocess.run(
                        [str(installation.python), "-m", "quantide.cli", "control", "--uninstall"],
                        env=installation.environment,
                        check=False,
                        timeout=15,
                    )
                subprocess.run(
                    [str(installation.python), "-m", "quantide.cli", "service", "uninstall"],
                    env=installation.environment,
                    check=False,
                    timeout=60,
                )
            for log in Path(temporary).rglob("*.log"):
                shutil.copy2(log, evidence / log.name)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def main():
    """Publish evidence only for actual native installation checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=artifact_root() / "installers")
    parser.add_argument(
        "--report-dir", type=external_path, default=artifact_root() / "quality/installers"
    )
    args = parser.parse_args()
    evidence = args.report_dir
    evidence.mkdir(parents=True, exist_ok=True)
    work = artifact_root() / "work"
    work.mkdir(parents=True, exist_ok=True)
    for artifact in _verified_artifacts(args.directory, work):
        _verify_one(artifact, work, evidence)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
