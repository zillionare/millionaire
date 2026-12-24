"""Retire thread-owned connections even when a worker exits without teardown."""

import sqlite3
import threading
import weakref


class ConnectionLifetime:
    """The only owner of this token is the worker's thread-local dictionary."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        registry: set[sqlite3.Connection],
        lock: threading.RLock,
    ) -> None:
        registry.add(connection)
        weakref.finalize(self, _retire, connection, registry, lock)


def _retire(
    connection: sqlite3.Connection, registry: set[sqlite3.Connection], lock: threading.RLock
) -> None:
    # Explicit rebind and process shutdown may already have retired this handle.
    with lock:
        if connection in registry:
            registry.remove(connection)
            connection.close()
