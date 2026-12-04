"""Test-only worker for real cross-process profile initialization evidence.

Run by path so no test package is imported in the child:

    python _profile_init_worker.py init <config> <data|-> <result.json> <start>
    python _profile_init_worker.py hold <config> <data|-> <ready> <release>

``init`` waits for ``start`` to exist, then calls ``initialize_v1_profile``.
``hold`` takes the same profile locks and waits for ``release`` so a test can
prove another process waits instead of writing.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quantide.migrations import (  # noqa: E402
    ProfileInitError,
    initialize_v1_profile,
)
from quantide.migrations import initialize as initialize_module  # noqa: E402


def _data_home(value: str) -> str | None:
    return None if value == "-" else value


def _wait_for(path: Path, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out waiting for {path.name}")
        time.sleep(0.01)


def _init(config: str, data: str, result: str, start: str) -> None:
    payload: dict[str, object]
    try:
        _wait_for(Path(start))
        profile = initialize_v1_profile(config, data_home=_data_home(data), app_version="0.6.0")
        payload = {
            "state": str(profile.inspection.state),
            "created": profile.created,
            "checksums_verified": profile.inspection.checksums_verified,
        }
    except ProfileInitError as error:
        payload = {"state": str(error.state), "stage": error.stage, "created": False}
    except Exception as error:  # pragma: no cover - diagnostic only
        payload = {"state": "FAILED", "detail": type(error).__name__}
    Path(result).write_text(json.dumps(payload), encoding="utf-8")


def _hold(config: str, data: str, ready: str, release: str) -> None:
    roots = initialize_module._resolve_roots(config, _data_home(data))  # noqa: SLF001
    locks = initialize_module._acquire_locks(roots, 30.0)  # noqa: SLF001
    try:
        Path(ready).write_text("ready", encoding="utf-8")
        _wait_for(Path(release))
    finally:
        initialize_module._release_locks(locks)  # noqa: SLF001


def main(argv: list[str]) -> int:
    mode = argv[1]
    if mode == "init":
        _init(argv[2], argv[3], argv[4], argv[5])
        return 0
    if mode == "hold":
        _hold(argv[2], argv[3], argv[4], argv[5])
        return 0
    raise SystemExit(f"unknown mode: {mode}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
