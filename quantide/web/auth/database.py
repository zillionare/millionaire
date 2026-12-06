# auth/database.py
import threading
from pathlib import Path
from typing import Any

from fastlite import database

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_db_path

_APSW_HOOK_LOCK = threading.Lock()


def _open_auth_database(db_path: str | Path) -> Any:
    """Open fastlite in DELETE journal mode without apsw's global WAL hook."""
    import apsw

    with _APSW_HOOK_LOCK:
        saved_hooks = list(apsw.connection_hooks)
        apsw.connection_hooks[:] = []
        try:
            db_instance = database(db_path, wal=False)
        finally:
            apsw.connection_hooks[:] = saved_hooks
    if str(db_path) != ":memory:":
        db_instance.conn.execute("PRAGMA busy_timeout = 30000")
    return db_instance


class AuthDatabase:
    """Database manager owned by auth system"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            db_path = get_app_db_path()
        if str(db_path) != ":memory:":
            db_path = external_runtime_path(db_path)
        # Ensure directory exists
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # Keep DELETE journal mode so idle crashes and live read-only upgrade
        # checks never trip on persistent WAL/SHM sidecars.
        self.db = _open_auth_database(db_path)
        self.db_path = str(db_path)

        # Table references (will be populated)
        self.users = None
        self.sessions = None  # Optional session storage
        self.audit_log = None  # Optional security audit

    def initialize_auth_tables(self) -> Any:
        # Force User to be fully processed as a dataclass
        import dataclasses

        from .models import User

        if not dataclasses.is_dataclass(User):
            raise Exception("User is not a proper dataclass!")

        self.users = self.db.create(User, pk=User.pk)

        return self.db

    def get_db(self) -> Any:
        """Get database instance for app to add tables"""
        return self.db

    def close(self) -> None:
        """Release the authentication database's own connection and file handle."""
        self.db.close()
