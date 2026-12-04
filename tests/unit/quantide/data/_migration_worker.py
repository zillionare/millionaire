"""Test-only worker for real cross-process migration lock evidence.

Run by path so no test package is imported in the child:

    python _migration_worker.py hold <lock> <ready> <release>
    python _migration_worker.py apply <db> <lock> <result.json>

The ``apply`` mode registers a test-only v1 -> v2 migration. It is never part
of the production registry.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from filelock import FileLock  # noqa: E402

from quantide.migrations import (  # noqa: E402
    Migration,
    MigrationContext,
    MigrationError,
    MigrationRegistry,
    RunnerState,
    apply_migrations,
)

CHECKSUM_V1 = "sha256:" + "1" * 64
CHECKSUM_V2 = "sha256:" + "2" * 64


def _noop(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del connection, context


def _apply_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    connection.execute("ALTER TABLE accounts RENAME COLUMN display_name TO label")
    connection.execute("ALTER TABLE orders ADD COLUMN status_code INTEGER NOT NULL DEFAULT -1")
    connection.execute(
        "UPDATE orders SET status_code = CASE status "
        "WHEN 'new' THEN 0 WHEN 'filled' THEN 1 ELSE -1 END"
    )
    connection.execute("ALTER TABLE orders ADD COLUMN gross_cents INTEGER NOT NULL DEFAULT 0")
    connection.execute("UPDATE orders SET gross_cents = quantity * unit_price_cents")


def _verify_v2(connection: sqlite3.Connection, context: MigrationContext) -> None:
    del context
    if connection.execute("SELECT COUNT(*) FROM orders WHERE status_code = -1").fetchone()[0] != 0:
        raise AssertionError("unmapped order status")


def registry() -> MigrationRegistry:
    return MigrationRegistry(
        (
            Migration(1, "v1_baseline", CHECKSUM_V1, _noop, _noop),
            Migration(2, "v2_normalize_orders", CHECKSUM_V2, _apply_v2, _verify_v2),
        )
    )


def _hold(lock_path: str, ready_path: str, release_path: str) -> None:
    lock = FileLock(lock_path, timeout=30)
    lock.acquire()
    try:
        Path(ready_path).write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 60
        while not Path(release_path).exists():
            if time.monotonic() > deadline:
                raise TimeoutError("release handshake timed out")
            time.sleep(0.02)
    finally:
        lock.release()


def _apply(db_path: str, lock_path: str, result_path: str) -> None:
    payload: dict[str, object]
    try:
        result = apply_migrations(db_path, registry=registry(), lock_path=lock_path, lock_timeout=0)
        payload = {
            "state": "OK",
            "applied": list(result.applied),
            "from_version": result.from_version,
            "to_version": result.to_version,
        }
    except MigrationError as error:
        payload = {
            "state": str(error.state),
            "stage": error.stage,
            "applied": [],
        }
    except Exception as error:  # pragma: no cover - diagnostic only
        payload = {"state": RunnerState.FAILED.value, "detail": type(error).__name__}
    Path(result_path).write_text(json.dumps(payload), encoding="utf-8")


def main(argv: list[str]) -> int:
    mode = argv[1]
    if mode == "hold":
        _hold(argv[2], argv[3], argv[4])
        return 0
    if mode == "apply":
        _apply(argv[2], argv[3], argv[4])
        return 0
    raise SystemExit(f"unknown mode: {mode}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
