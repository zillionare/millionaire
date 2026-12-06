"""Native service management for the installed standalone application."""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from xml.etree.ElementTree import Element, ParseError, SubElement, parse, tostring

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_config_dir, normalize_data_home
from quantide.core.atomic_files import atomic_path

if TYPE_CHECKING:
    import pwd

    from quantide.service.winsw_handoff import UpgradeHandoff

SERVICE_NAME = os.environ.get("MILLIONAIRE_SERVICE_NAME", "millionaire")
LABEL = f"ai.quantide.{SERVICE_NAME}"


class _WindowsCtypes(Protocol):
    WinDLL: Callable[..., Any]
    WinError: Callable[[int], OSError]
    get_last_error: Callable[[], int]


def install_root() -> Path:
    """Resolve the bundled runtime's parent without following install symlinks."""
    executable = Path(sys.executable)
    parts = executable.parts
    if (
        len(parts) >= 5
        and parts[-2] == "MacOS"
        and parts[-3] == "Contents"
        and parts[-4].endswith(".app")
    ):
        return executable.parents[3]
    prefix = Path(sys.prefix)
    if prefix.name == "runtime":
        return prefix.parent
    return prefix.resolve().parent


def _run(command: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=check, capture_output=True, text=True)


def _launchd_path(system: bool = False) -> Path:
    directory = Path("/Library/LaunchDaemons") if system else Path.home() / "Library/LaunchAgents"
    return directory / f"{LABEL}.plist"


def _launchd_profile(
    system: bool, user: str | None
) -> tuple[dict[str, str], pwd.struct_passwd | None]:
    if not system:
        return _environment(), None
    if not user or user == "root":
        raise ValueError("A system service requires --user with an existing non-root account")
    import pwd

    owner = pwd.getpwnam(user)
    base = Path("/Library/Application Support/Millionaire")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(base, owner.pw_uid, owner.pw_gid)
    environment = {
        name: str(external_runtime_path(os.environ.get(name, "").strip() or base / folder))
        for name, folder in (("QUANTIDE_CONFIG_HOME", "config"), ("QUANTIDE_DATA_HOME", "data"))
    }
    for directory in [
        *map(Path, environment.values()),
        Path(environment["QUANTIDE_CONFIG_HOME"]) / "logs",
    ]:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(directory, owner.pw_uid, owner.pw_gid)
    environment.update(HOME=owner.pw_dir, USER=owner.pw_name, LOGNAME=owner.pw_name)
    status = base.parent / "Millionaire-Status"
    status.mkdir(mode=0o755, parents=True, exist_ok=True)
    status.chmod(0o755)
    os.chown(status, owner.pw_uid, owner.pw_gid)
    environment["QUANTIDE_PUBLIC_WEB_PORT"] = str(status / "web-port")
    return environment, owner


def _environment() -> dict[str, str]:
    return {
        "QUANTIDE_CONFIG_HOME": str(get_app_config_dir()),
        "QUANTIDE_DATA_HOME": normalize_data_home(),
    }


def service_launcher() -> Path | None:
    """Return the bundled macOS launcher that keeps Local Network identity."""
    if sys.platform != "darwin":
        return None
    launcher = install_root() / "MillionaireService.app/Contents/MacOS/MillionaireService"
    return launcher if launcher.is_file() else None


def _launchd_program() -> list[str]:
    launcher = service_launcher()
    executable = str(launcher) if launcher is not None else sys.executable
    return [executable, "-m", "quantide.cli"]


def _install_launchd(system: bool = False, user: str | None = None) -> None:
    environment, owner = _launchd_profile(system, user)
    Path(environment["QUANTIDE_CONFIG_HOME"]).mkdir(mode=0o700, parents=True, exist_ok=True)
    logs = Path(environment["QUANTIDE_CONFIG_HOME"]) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "Label": LABEL,
        "ProgramArguments": _launchd_program(),
        "EnvironmentVariables": environment,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ExitTimeOut": 30,
        "StandardOutPath": str(logs / "service.log"),
        "StandardErrorPath": str(logs / "service-error.log"),
    }
    if owner is not None:
        import grp

        payload["UserName"] = owner.pw_name
        payload["GroupName"] = grp.getgrgid(owner.pw_gid).gr_name
    with atomic_path(_launchd_path(system)) as temporary:
        temporary.write_bytes(plistlib.dumps(payload))
        temporary.chmod(0o644)


def _systemd_base() -> Path:
    """Durable, service-owned base for the Linux profile and runtime data.

    The unit runs with ``ProtectSystem=strict``/``ProtectHome=true``, so only
    this base (and ``/run/<name>``) stays writable. It defaults to
    ``/var/lib/millionaire``; ``MILLIONAIRE_SERVICE_HOME`` may pin another
    service-owned base explicitly.
    """
    configured = os.environ.get("MILLIONAIRE_SERVICE_HOME", "").strip()
    return Path(configured) if configured else Path("/var/lib/millionaire")


def _systemd_profile_roots() -> tuple[Path, Path]:
    """Effective config/data roots the systemd unit must persist.

    Defaults to ``<base>/config`` and ``<base>/data``. The installer overrides
    each root through ``QUANTIDE_CONFIG_HOME``/``QUANTIDE_DATA_HOME`` when it
    rebuilds a verified pre-migration backup, so the unit must carry those exact
    roots instead of the hard-coded default.
    """
    base = _systemd_base()
    config = os.environ.get("QUANTIDE_CONFIG_HOME", "").strip()
    data = os.environ.get("QUANTIDE_DATA_HOME", "").strip()
    return (
        Path(config) if config else base / "config",
        Path(data) if data else base / "data",
    )


def _systemd_serves(base: Path, roots: tuple[Path, ...]) -> bool:
    """Whether every ``root`` lives under the one writable service base.

    A profile outside the base (for example a temporary recovery copy) could
    only be served by widening the unit's system-wide write permissions, so it
    is refused rather than silently registered against the wrong directory.
    """
    try:
        resolved = base.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            root.resolve().relative_to(resolved)
        except (OSError, ValueError):
            return False
    return True


def _systemd_assignment(name: str, value: str) -> str:
    """Render one ``Environment=`` line, quoting values that would be split."""
    text = str(value)
    if any(character.isspace() for character in text) or '"' in text:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'Environment="{name}={escaped}"'
    return f"Environment={name}={text}"


def _systemd_writable_paths(paths: tuple[Path, ...]) -> str:
    """Serialize a ``ReadWritePaths=`` list so each path stays one entry.

    systemd splits this directive on whitespace, so any path containing a space
    must be quoted as a single unit. Without this, ``<base> /run/<name>`` with a
    spaced base would split into bogus ``.../service`` and ``base`` entries.
    """
    rendered: list[str] = []
    for path in paths:
        text = str(path)
        if any(character.isspace() for character in text) or '"' in text:
            escaped = text.replace("\\", "\\\\").replace('"', '\\"')
            rendered.append(f'"{escaped}"')
        else:
            rendered.append(text)
    return " ".join(rendered)


def _windows_base() -> Path:
    """Durable, service-owned base for the Windows profile and runtime data."""
    return external_runtime_path(
        os.environ.get("MILLIONAIRE_SERVICE_HOME", "").strip()
        or Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Millionaire"
    )


def _windows_profile_roots(base: Path) -> tuple[Path, Path]:
    """Default config/data roots for a genuinely fresh install.

    Only reached when there is no existing WinSW job and no handoff record (a
    prepared upgrade always carries a handoff and never re-derives the pair).
    An explicit ``QUANTIDE_CONFIG_HOME``/``QUANTIDE_DATA_HOME`` may set the roots
    for a fresh install; otherwise the durable ``<base>/config`` and
    ``<base>/data`` defaults are used.
    """
    config = os.environ.get("QUANTIDE_CONFIG_HOME", "").strip()
    data = os.environ.get("QUANTIDE_DATA_HOME", "").strip()
    return (
        Path(config) if config else base / "config",
        Path(data) if data else base / "data",
    )


def _windows_serves(base: Path, roots: tuple[Path, ...]) -> bool:
    """Whether every ``root`` lives under the service-owned Windows base.

    WinSW runs as the service account and cannot reach an arbitrary temporary
    recovery copy, so both roots must stay under the durable base. Anything else
    is refused rather than silently registered against ``<base>/config``.
    """
    try:
        resolved = base.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            root.resolve().relative_to(resolved)
        except (OSError, ValueError):
            return False
    return True


def registration_supported(config: str | Path, data: str | Path) -> bool:
    """Whether this platform's service registration can persist these roots.

    The precheck and the real unit/job share one contract so it can never claim
    support the generated registration does not actually persist:

    - macOS launchd writes the exact config/data roots into the job, so any
      readable location works;
    - Windows WinSW and Linux systemd keep only their durable service base
      reachable/writable, so both roots must live under that base.
    """
    if sys.platform == "darwin":
        return True
    if sys.platform == "win32":
        return _windows_serves(_windows_base(), (Path(config), Path(data)))
    return _systemd_serves(_systemd_base(), (Path(config), Path(data)))


class WinswProfileError(ValueError):
    """The existing WinSW job does not resolve to exactly one safe profile."""


_WINSW_ROOT_NAMES = ("QUANTIDE_CONFIG_HOME", "QUANTIDE_DATA_HOME")


def _winsw_env_values(root: Element) -> dict[str, str]:
    """Return exactly one value per required WinSW root, or refuse."""
    found: dict[str, list[str]] = {name: [] for name in _WINSW_ROOT_NAMES}
    for element in root.findall("env"):
        name = element.get("name")
        if name not in found:
            continue
        value = element.get("value")
        if not value:
            raise WinswProfileError(f"WinSW environment {name} is empty")
        found[name].append(value)
    for name, values in found.items():
        if len(values) != 1:
            raise WinswProfileError(
                f"WinSW configuration must define exactly one {name}, found {len(values)}"
            )
    return {name: values[0] for name, values in found.items()}


def _winsw_safe_root(name: str, value: str, resolved_base: Path) -> Path:
    """Accept one WinSW root only when absolute, safe and under the base."""
    candidate = Path(value)
    if not candidate.is_absolute() or ".." in candidate.parts:
        raise WinswProfileError(f"WinSW {name} is not an absolute safe path")
    try:
        candidate.resolve().relative_to(resolved_base)
    except (OSError, ValueError):
        raise WinswProfileError(f"WinSW {name} is outside the service-owned base") from None
    return candidate


def resolve_winsw_profile(xml_path: str | Path) -> tuple[Path, Path]:
    """Read the profile roots the existing WinSW job actually selects.

    The upgrade preflight must inspect the profile the running service uses, not
    a hard-coded ``commonappdata/config``. This parses the committed
    ``millionaire-service.xml`` read-only and requires *exactly one*
    ``QUANTIDE_CONFIG_HOME`` and *exactly one* ``QUANTIDE_DATA_HOME``. A missing
    or ambiguous job, a missing root, a relative/``..`` root, or a root outside
    the service-owned base is refused -- never silently defaulted. The caller
    then checks that profile with the candidate runtime.
    """
    try:
        root = parse(Path(xml_path)).getroot()
    except (OSError, ParseError):
        raise WinswProfileError("cannot read the existing WinSW configuration") from None
    if root.tag != "service":
        raise WinswProfileError("the existing WinSW configuration is not a service")
    values = _winsw_env_values(root)
    try:
        resolved_base = _windows_base().resolve()
    except OSError:
        raise WinswProfileError("cannot resolve the Windows service base") from None
    roots = [_winsw_safe_root(name, values[name], resolved_base) for name in _WINSW_ROOT_NAMES]
    return roots[0], roots[1]


def _install_systemd() -> None:
    base = _systemd_base()
    config, data = _systemd_profile_roots()
    if not _systemd_serves(base, (config, data)):
        # Refuse before writing the unit or touching the service manager: this
        # profile cannot be persisted without widening system-wide permissions.
        raise ValueError(
            "systemd 服务无法安全持久化该 profile 根；恢复目录必须位于 "
            f"{base} 之下，拒绝写入 unit 或调用服务管理器。"
        )
    destination = Path("/etc/systemd/system") / f"{SERVICE_NAME}.service"
    executable = str(Path(sys.executable).resolve()).replace('"', '\\"')
    content = (
        "[Unit]\nDescription=Millionaire\nAfter=network-online.target\n"
        "Wants=network-online.target\n[Service]\nType=simple\n"
        "User=millionaire\nGroup=millionaire\n"
        f'ExecStart="{executable}" -m quantide.cli\n'
        f"{_systemd_assignment('QUANTIDE_CONFIG_HOME', str(config))}\n"
        f"{_systemd_assignment('QUANTIDE_DATA_HOME', str(data))}\n"
        f"Environment=QUANTIDE_PUBLIC_WEB_PORT=/run/{SERVICE_NAME}/web-port\n"
        f"RuntimeDirectory={SERVICE_NAME}\n"
        "RuntimeDirectoryMode=0755\nRuntimeDirectoryPreserve=yes\n"
        "Restart=on-failure\nRestartSec=10\nTimeoutStopSec=30\n"
        "KillSignal=SIGTERM\nUMask=0077\nNoNewPrivileges=true\n"
        "ProtectSystem=strict\nProtectHome=true\n"
        # The two profile roots are guaranteed to live under ``base``, so the
        # existing writable base already grants exactly those roots without
        # widening the unit's system-wide permissions. Serialize it so a base
        # containing spaces stays a single, controlled entry.
        f"ReadWritePaths={_systemd_writable_paths((base, Path('/run') / SERVICE_NAME))}\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )
    with atomic_path(destination) as temporary:
        temporary.write_text(content, encoding="utf-8")
    _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "enable", SERVICE_NAME])


def _bind_prepared_pair(root: Path, handoff: UpgradeHandoff) -> tuple[Path, Path]:
    """Require the current XML to match the prepared record, then return its pair.

    The upgrade must register the *same* pair the preflight verified: the current
    XML must still be byte-identical to the prepared one and resolve to the
    recorded roots. A replaced XML is refused and the original file is left as is.
    """
    from quantide.service.winsw_handoff import file_sha256

    xml_path = root / "millionaire-service.xml"
    if not xml_path.exists():
        raise ValueError("预检后服务配置被删除；拒绝把已预检升级当作全新安装覆盖既有 profile。")
    try:
        current_sha = file_sha256(xml_path)
    except OSError:
        raise ValueError("无法读取当前服务配置以核对升级交接。") from None
    if current_sha != handoff.xml_sha256:
        raise ValueError("服务配置在预检后已被替换；拒绝登记与预检不符的 profile，保留原文件。")
    try:
        current_pair = resolve_winsw_profile(xml_path)
    except WinswProfileError as error:
        raise ValueError(f"当前服务配置无法安全解析，拒绝改写：{error}") from None
    recorded = (Path(handoff.config_home), Path(handoff.data_home))
    if (
        current_pair[0].resolve() != recorded[0].resolve()
        or current_pair[1].resolve() != recorded[1].resolve()
    ):
        raise ValueError("当前服务配置与预检记录不一致；拒绝登记另一套 profile。")
    return recorded


def _windows_install_roots(base: Path, root: Path) -> tuple[Path, Path]:
    """Resolve the pair to register, honoring the same-round handoff record.

    - If a handoff record is present (the normal upgrade), the current XML must
      still be byte-identical to the one the preflight verified and resolve to
      the recorded pair; otherwise refuse and keep the original. Ambient
      environment variables are ignored for an upgrade: only the preflight's
      explicit record authorizes the pair.
    - If an existing XML is present but the handoff record is missing, this is a
      prepared upgrade whose record was lost/deleted -- refuse rather than treat
      it as a fresh install and overwrite the verified roots.
    - Only a genuinely fresh install (no XML and no handoff) uses the default
      roots (or an explicit recovery override, which is its own authorization).
    """
    from quantide.service.winsw_handoff import (
        HANDOFF_FILE_NAME,
        MODE_RECOVERY,
        HandoffError,
        read_handoff,
    )

    xml_path = root / "millionaire-service.xml"
    try:
        handoff = read_handoff(root / HANDOFF_FILE_NAME)
    except HandoffError as error:
        raise ValueError(f"升级交接记录不可用，拒绝改写服务配置：{error}") from None

    if handoff is not None:
        if handoff.mode == MODE_RECOVERY:
            # An explicit recovery authorization carries its own pair; the
            # recovery flow already validated it. Ignore env and the old XML.
            return Path(handoff.config_home), Path(handoff.data_home)
        return _bind_prepared_pair(root, handoff)

    if xml_path.exists():
        # A managed job exists but this round left no handoff: refuse rather than
        # silently re-derive (the exact bypass this closes).
        raise ValueError("既有服务配置缺少本次升级的交接记录；拒绝在无预检绑定的情况下改写。")

    # Genuinely fresh install: default roots, or an explicit recovery override.
    return _windows_profile_roots(base)


def _is_empty_or_absent(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return True
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        return not any(path.iterdir())
    except OSError:
        return False


def _initialize_fresh_windows_pair(root: Path, config_dir: Path, data_dir: Path) -> None:
    """Create a paired v1 profile for a brand-new separate-root Windows install.

    Fresh Windows installs register ``<base>/config`` and ``<base>/data`` in
    WinSW. Initializing that pair explicitly ensures first boot and subsequent
    upgrades both observe one genuinely paired profile instead of a
    same-directory fallback that diverges from ``QUANTIDE_DATA_HOME``.
    """
    from quantide.migrations.initialize import initialize_v1_profile

    if (root / "millionaire-service.xml").exists() or config_dir.resolve() == data_dir.resolve():
        return
    if not (_is_empty_or_absent(config_dir) and _is_empty_or_absent(data_dir)):
        return
    config_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    initialize_v1_profile(config_dir, data_home=data_dir)


def _install_windows() -> None:
    root = external_runtime_path(install_root())
    base = _windows_base()
    config, data = _windows_install_roots(base, root)
    if not _windows_serves(base, (config, data)):
        # Refuse before writing the WinSW XML or invoking the manager: the job
        # cannot persist this profile without reaching outside its service base.
        raise ValueError(
            "Windows 服务无法安全持久化该 profile 根；恢复目录必须位于 "
            f"{base} 之下，拒绝写入配置或调用服务管理器。"
        )
    _initialize_fresh_windows_pair(root, config, data)
    directory = base
    directory.mkdir(parents=True, exist_ok=True)
    service = Element("service")
    values = {
        "id": SERVICE_NAME,
        "name": "Millionaire",
        "description": "Millionaire research service",
        "executable": str(Path(sys.executable)),
        "arguments": "-m quantide.cli",
        "workingdirectory": str(directory),
        "startmode": "Automatic",
        "stoptimeout": "30sec",
        "logpath": str(directory / "logs"),
    }
    for key, value in values.items():
        SubElement(service, key).text = value
    for env_name, env_value in (
        ("QUANTIDE_CONFIG_HOME", config),
        ("QUANTIDE_DATA_HOME", data),
    ):
        SubElement(service, "env", {"name": env_name, "value": str(env_value)})
    status = directory.parent / f"{directory.name}-Status"
    status.mkdir(parents=True, exist_ok=True)
    SubElement(
        service,
        "env",
        {
            "name": "QUANTIDE_PUBLIC_WEB_PORT",
            "value": str(status / "web-port"),
        },
    )
    SubElement(service, "onfailure", {"action": "restart", "delay": "10 sec"})
    SubElement(service, "log", {"mode": "roll-by-size"})
    config = root / "millionaire-service.xml"
    with atomic_path(config) as temporary:
        temporary.write_bytes(tostring(service, encoding="utf-8", xml_declaration=True))
    wrapper = str(root / "millionaire-service.exe")
    existing = _run(["sc.exe", "query", SERVICE_NAME], check=False)
    if existing.returncode == 0:
        _run(["sc.exe", "config", SERVICE_NAME, "binPath=", f'"{wrapper}"', "start=", "auto"])
    else:
        _run([wrapper, "install"])


def _launchd_action(action: str, system: bool = False) -> subprocess.CompletedProcess[str]:
    domain = "system" if system else f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    current = _run(["launchctl", "print", target], check=False)
    if action == "status":
        return current
    if action == "stop":
        if current.returncode != 0:
            return subprocess.CompletedProcess([], 0, "Service is stopped", "")
        pid = re.search(r"\bpid = (\d+)", current.stdout)
        result = _run(["launchctl", "bootout", target], check=False)
        if pid:
            _wait_for_exit(int(pid.group(1)))
        return result
    if current.returncode == 0:
        return _run(["launchctl", "kickstart", target], check=False)
    for attempt in range(6):
        result = _run(["launchctl", "bootstrap", domain, str(_launchd_path(system))], check=False)
        if result.returncode == 0:
            return result
        time.sleep(min(0.5 * (attempt + 1), 2))
    return result


def _wait_for_exit(pid: int) -> None:
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise TimeoutError(f"Service process {pid} did not stop")


def _windows_service_state() -> int:
    """Read the SCM state without depending on localized sc.exe output."""
    import ctypes
    from ctypes import wintypes

    class ServiceStatus(ctypes.Structure):
        """Native SERVICE_STATUS layout, with no locale-dependent text fields."""

        _fields_ = [
            (name, wintypes.DWORD)
            for name in (
                "service_type",
                "current_state",
                "controls",
                "exit_code",
                "specific_exit_code",
                "checkpoint",
                "wait_hint",
            )
        ]

    # These ctypes APIs exist on Windows, while type checking also runs on POSIX.
    windows_ctypes = cast(_WindowsCtypes, ctypes)
    api = windows_ctypes.WinDLL("advapi32", use_last_error=True)
    windows_error = windows_ctypes.WinError
    last_error = windows_ctypes.get_last_error
    api.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    api.OpenSCManagerW.restype = wintypes.HANDLE
    api.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
    api.OpenServiceW.restype = wintypes.HANDLE
    api.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(ServiceStatus)]
    api.QueryServiceStatus.restype = wintypes.BOOL
    api.CloseServiceHandle.argtypes = [wintypes.HANDLE]
    api.CloseServiceHandle.restype = wintypes.BOOL
    manager = api.OpenSCManagerW(None, None, 1)
    if not manager:
        raise windows_error(last_error())
    try:
        handle = api.OpenServiceW(manager, SERVICE_NAME, 4)
        if not handle:
            raise windows_error(last_error())
        try:
            status = ServiceStatus()
            if not api.QueryServiceStatus(handle, ctypes.byref(status)):
                raise windows_error(last_error())
            return int(status.current_state)
        finally:
            api.CloseServiceHandle(handle)
    finally:
        api.CloseServiceHandle(manager)


def _wait_windows_service_stopped(timeout: float = 35) -> None:
    """Wait for SCM SERVICE_STOPPED even after a successful WinSW command."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _windows_service_state() == 1:
            return
        time.sleep(0.2)
    raise TimeoutError(f"Windows service {SERVICE_NAME} did not finish stopping")


def _windows_action(action: str) -> subprocess.CompletedProcess[str]:
    """Serialize stop/start and removal against actual service completion."""
    if action == "uninstall":
        stopped = _windows_action("stop")
        if stopped.returncode != 0:
            return stopped
    if action == "start" and _windows_service_state() == 3:
        _wait_windows_service_stopped()
    result = _run([str(install_root() / "millionaire-service.exe"), action], check=False)
    if action == "stop" and result.returncode == 0:
        _wait_windows_service_stopped()
    return result


def manage_service(action: str, *, system: bool = False, user: str | None = None) -> int:
    """Manage a registered OS service; controller exit never stops the service."""
    if action == "install":
        if sys.platform == "darwin":
            _install_launchd(system, user)
        elif sys.platform == "win32":
            _install_windows()
        else:
            _install_systemd()
        return 0
    if sys.platform == "darwin":
        if action == "uninstall":
            _launchd_action("stop", system)
            _launchd_path(system).unlink(missing_ok=True)
            return 0
        result = _launchd_action(action, system)
    elif sys.platform == "win32":
        result = _windows_action(action)
    else:
        if action == "uninstall":
            _run(["systemctl", "disable", "--now", SERVICE_NAME], check=False)
            (Path("/etc/systemd/system") / f"{SERVICE_NAME}.service").unlink(missing_ok=True)
            _run(["systemctl", "daemon-reload"])
            return 0
        result = _run(["systemctl", action, SERVICE_NAME], check=False)
    print(result.stdout or result.stderr)
    return result.returncode
