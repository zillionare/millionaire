"""Fresh-process probe for read-only upgrade CLI regression tests.

The worker blocks socket operations with an audit hook, runs the real CLI and
records whether any Web module or initialized SQLite singleton appeared. Test
fixtures live entirely outside the source checkout.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _block_network(event: str, args: tuple[object, ...]) -> None:
    del args
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise RuntimeError("network access is disabled for this probe")


def main(argv: list[str]) -> int:
    config_home = Path(argv[1])
    data_home = None if argv[2] == "-" else Path(argv[2])
    result_path = Path(argv[3])
    command = argv[4:]
    os.environ["QUANTIDE_CONFIG_HOME"] = str(config_home)
    if data_home is None:
        os.environ.pop("QUANTIDE_DATA_HOME", None)
    else:
        os.environ["QUANTIDE_DATA_HOME"] = str(data_home)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.addaudithook(_block_network)
    from quantide.cli import main as cli_main

    exit_code = cli_main(command)
    sqlite_module = sys.modules.get("quantide.data.sqlite")
    database = getattr(sqlite_module, "db", None) if sqlite_module else None
    result = {
        "exit_code": exit_code,
        "web_imported": any(
            name in sys.modules
            for name in ("quantide.web", "quantide.app_factory", "quantide.app")
        ),
        "research_imported": "quantide.service.research_cli" in sys.modules,
        "sqlite_initialized": bool(getattr(database, "_initialized", False)),
    }
    result_path.write_text(json.dumps(result), encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
