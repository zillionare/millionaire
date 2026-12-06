"""Cold-start probe: boot the real factory in a fresh process and report state.

Run as a script so no test package is imported in the child::

    python cold_start_worker.py <config-home> <result.json>

The child sets no extra in-process state; the startup guard, manifest checks
and runtime bootstrap all read only the files on disk.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from starlette.testclient import TestClient  # noqa: E402

from quantide.app_factory import create_app  # noqa: E402


def main(argv: list[str]) -> int:
    config_home = Path(argv[1])
    result_path = Path(argv[2])
    payload: dict[str, object]
    try:
        # Offline stub for the startup maintenance job only; the storage guard,
        # manifest checks and runtime bootstrap above still read the real files.
        with patch(
            "quantide.service.maintenance.maintain_data",
            return_value="cold-start worker offline stub",
        ):
            app = create_app(app_config_dir=config_home, enforce_single_instance=False)
            with TestClient(app) as client:
                health = client.get("/api/health")
                wizard = client.get("/init-wizard/", follow_redirects=False)
        payload = {
            "startup_error": str(getattr(app.state, "startup_error", "") or ""),
            "runtime": getattr(app.state, "runtime", None) is not None,
            "health_status": health.status_code,
            "wizard_status": wizard.status_code,
        }
    except Exception as error:  # pragma: no cover - diagnostic only
        payload = {"failed": type(error).__name__, "detail": str(error)}
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
