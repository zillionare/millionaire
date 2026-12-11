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


def verify_checksum(artifact):
    """Never install an artifact that differs from its published checksum."""
    expected = artifact.with_name(artifact.name + ".sha256").read_text(encoding="utf-8").split()[0]
    if hashlib.sha256(artifact.read_bytes()).hexdigest() != expected:
        raise ValueError("Installer checksum mismatch")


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
        if self.home_root is not None:
            # The current-user-home package runs postinstall as the real user
            # with only HOME honoured from the caller; defaults then resolve
            # beneath this isolated home.
            self.environment["HOME"] = str(self.home_root)
            self.environment["XDG_CONFIG_HOME"] = str(self.home_root / ".config")
        self.python = None
        self.config = config_home
        self.source = directory / "extracted"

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
            home = self.home_root if self.home_root is not None else Path.home()
            environment = {**os.environ, "HOME": str(home)}
            run(
                ["installer", "-pkg", self.artifact, "-target", "CurrentUserHomeDirectory"],
                environment,
            )
            self.python = home / ".local/share/millionaire/current/runtime/bin/python3.13"
            self.config = home / ".config/millionaire"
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
            self.environment["HOME"] = str(home)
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
                home = self.home_root if self.home_root is not None else Path.home()
                return [home / ".local/bin/millionaire"]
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
                # The package leaves the installed archive beside the runtime;
                # its uninstaller retains user data like the archive's script.
                home = self.home_root if self.home_root is not None else Path.home()
                run(
                    ["sh", home / ".local/share/millionaire/uninstall.sh"],
                    self.environment,
                )
            else:
                # End users may run the archive's script from their extraction folder.
                run(["sh", next(self.source.glob("*/uninstall.sh"))], self.environment)
        else:
            run(["dpkg", "--remove", "millionaire"], self.environment)


def verify(installation):
    """Assert persistence and recovery, rather than only successful installer exits."""
    # Refuse to operate if another application already owns the production port.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 8130))
    if sys.platform == "darwin" and installation.package:
        # Installer gives postinstall a fixed environment, so the package cannot
        # take MILLIONAIRE_SERVICE_NAME. Refuse to displace a real installation
        # that already registers the production launchd job for this account.
        installed = Path.home() / "Library/LaunchAgents/ai.quantide.millionaire.plist"
        registered = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/ai.quantide.millionaire"],
            capture_output=True,
        )
        if installed.exists() or registered.returncode == 0:
            raise RuntimeError(
                "A Millionaire service is already registered for this account; "
                "the macOS package acceptance would replace it. "
                "Remove or stop that installation before verifying the package."
            )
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
    artifacts = [
        path
        for path in args.directory.iterdir()
        if path.name.endswith((".tar.gz", ".deb", ".exe", ".pkg"))
    ]
    expected = 2 if sys.platform == "darwin" else 1
    if len(artifacts) != expected:
        raise ValueError(
            f"Expected {expected} native installer(s) for this platform, found {len(artifacts)}"
        )
    evidence = args.report_dir
    evidence.mkdir(parents=True, exist_ok=True)
    work = artifact_root() / "work"
    work.mkdir(parents=True, exist_ok=True)
    for artifact in sorted(artifacts):
        _verify_one(artifact, work, evidence)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
