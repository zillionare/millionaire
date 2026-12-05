"""Decide whether a recovered profile can be registered by the service manager.

The installer rebuilds a verified pre-migration backup into a controlled
recovery directory, then restarts the old runtime against it. On Linux the
systemd unit only keeps its durable service base writable, so a recovery
directory outside that base cannot be persisted without widening system-wide
permissions. This entry point lets the installer ask *before* it switches
``current`` or starts any service, so it never claims recovery with a unit that
would actually read the migrated profile.

Exit codes: ``0`` supported, ``1`` unsupported, ``2`` bad arguments.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: installer_registration CONFIG_HOME DATA_HOME", file=sys.stderr)
        return 2
    from quantide.service.host_service import registration_supported

    return 0 if registration_supported(args[0], args[1]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
