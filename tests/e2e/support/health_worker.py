"""Fresh-process probe for the version-aware ``/api/health`` payload.

Run as a script so no test package is imported in the child::

    python health_worker.py <config-home> <result.json>

The child sets no in-process state; the real factory creates and verifies the
fresh profile, then reports the health payload and startup error.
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
    try:
        with patch(
            "quantide.service.maintenance.maintain_data",
            return_value="health worker offline stub",
        ):
            app = create_app(app_config_dir=config_home, enforce_single_instance=False)
            with TestClient(app) as client:
                response = client.get("/api/health")
        payload = {
            "startup_error": str(getattr(app.state, "startup_error", "") or ""),
            "health_status": response.status_code,
            "health": json.loads(response.text),
        }
    except Exception as error:  # pragma: no cover - diagnostic only
        payload = {"failed": type(error).__name__, "detail": str(error)}
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
