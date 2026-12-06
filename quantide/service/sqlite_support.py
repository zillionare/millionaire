"""Shared SQLite connection helper for service-level ledgers.

Both the tracking ledger and the durable signal store keep their rows in the
application database and need identical connection semantics: WAL mode, row
objects, and one transaction per unit of work.  Keeping the opener here avoids
two copies drifting apart.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def open_connection(path: str | Path, *, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    """Open one connection, commit on success, and always close it."""
    connection = sqlite3.connect(path, timeout=timeout)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        with connection:
            yield connection
    finally:
        connection.close()


__all__ = ["open_connection"]
