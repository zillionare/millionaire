"""Compile the macOS applications without adding Python runtime dependencies."""

import plistlib
import subprocess
from pathlib import Path

SOURCE = Path(__file__).parent / "packaging/macos"
SERVICE_IDENTIFIER = "ai.quantide.millionaire.service"
LOCAL_NETWORK_DESCRIPTION = "Millionaire 需要访问本地网络中的 AI、行情和数据服务。"


def _sign(app: Path, identifier: str) -> None:
    subprocess.run(
        [
            "/usr/bin/codesign",
            "--force",
            "--sign",
            "-",
            "--identifier",
            identifier,
            str(app),
        ],
        check=True,
    )


def build_menu_app(payload):
    """Build a menu-only Cocoa application using the macOS CI toolchain."""
    app = payload / "Millionaire.app"
    contents = app / "Contents"
    executable = contents / "MacOS/MillionaireMenu"
    executable.parent.mkdir(parents=True)
    metadata = {
        "CFBundleIdentifier": "ai.quantide.millionaire.controller",
        "CFBundleExecutable": executable.name,
        "CFBundleName": "Millionaire",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "LSUIElement": True,
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
        "NSLocalNetworkUsageDescription": LOCAL_NETWORK_DESCRIPTION,
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(metadata))
    subprocess.run(
        [
            "xcrun",
            "swiftc",
            "-swift-version",
            "5",
            "-O",
            "-framework",
            "Cocoa",
            "-target",
            "arm64-apple-macosx13.0",
            "-module-cache-path",
            str(payload.parent / "swift-cache"),
            str(SOURCE / "MenuController.swift"),
            str(SOURCE / "main.swift"),
            "-o",
            str(executable),
        ],
        check=True,
    )
    _sign(app, "ai.quantide.millionaire.controller")
    return app


def build_service_app(payload):
    """Build the Python service launcher as a signed app bundle.

    A bare runtime interpreter has no bundle identity, so macOS denies Local
    Network access to launchd jobs. The launcher stays in one process and runs
    the embedded interpreter in-process, preserving the bundle identity.
    """
    app = payload / "MillionaireService.app"
    contents = app / "Contents"
    executable = contents / "MacOS/MillionaireService"
    executable.parent.mkdir(parents=True)
    metadata = {
        "CFBundleIdentifier": SERVICE_IDENTIFIER,
        "CFBundleExecutable": executable.name,
        "CFBundleName": "Millionaire Service",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
        "LSUIElement": True,
        "LSMinimumSystemVersion": "13.0",
        "NSLocalNetworkUsageDescription": LOCAL_NETWORK_DESCRIPTION,
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(metadata))
    subprocess.run(
        [
            "xcrun",
            "clang",
            "-O2",
            "-target",
            "arm64-apple-macosx13.0",
            "-o",
            str(executable),
            str(SOURCE / "service_launcher.c"),
        ],
        check=True,
    )
    _sign(app, SERVICE_IDENTIFIER)
    return app
