"""Use the application's SQLite library for every connection to the profile."""

import sqlite3
import threading
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import get_app_db_path

from .models import User


class _Users:
    """The account table shared by request threads; no cursor escapes the lock."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self.conn = conn
        self.lock = lock

    def _select(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(row) for row in self.conn.execute(sql, params)]

    def __call__(self, where: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if where == "username=?":
            return self._select("SELECT * FROM user WHERE username = ?", params)
        if where:
            raise ValueError("Unsupported user lookup")
        return self._select("SELECT * FROM user", ())

    def __getitem__(self, key: int) -> dict[str, Any] | None:
        rows = self._select("SELECT * FROM user WHERE id = ?", (key,))
        return rows[0] if rows else None

    def insert(self, user: User) -> User:
        with self.lock:
            cursor = self.conn.execute(
                "INSERT INTO user (username,email,password,role,created_at,last_login,active) "
                "VALUES (:username,:email,:password,:role,:created_at,:last_login,:active)",
                asdict(user),
            )
            user.id = cursor.lastrowid
        return user

    def update(self, *, id: int, **values: Any) -> None:
        allowed = {field.name for field in fields(User)} - {"id"}
        if not values or not values.keys() <= allowed:
            raise ValueError("Invalid user fields")
        assignments = ", ".join(f"{name} = ?" for name in values)
        with self.lock:
            cursor = self.conn.execute(
                f"UPDATE user SET {assignments} WHERE id = ?", (*values.values(), id)
            )
            if not cursor.rowcount:
                raise KeyError(id)

    def delete(self, key: int) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM user WHERE id = ?", (key,))


class AuthDatabase:
    """Keep the original user table in quantide.db, without a second SQLite library."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            db_path = get_app_db_path()
        if str(db_path) != ":memory:":
            db_path = external_runtime_path(db_path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        # Each operation is one statement. Avoid mixing APSW's independent file
        # locks and rollback journal with the sqlite3 connections in this process.
        self.conn = sqlite3.connect(
            self.db_path, timeout=30, check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.users = _Users(self.conn, self._lock)

    def initialize_auth_tables(self) -> "AuthDatabase":
        with self._lock:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS [user] ("
                "[id] INTEGER PRIMARY KEY, [username] TEXT, [email] TEXT, [password] TEXT, "
                "[role] TEXT, [created_at] TEXT, [last_login] TEXT, [active] INTEGER)"
            )
        return self

    def get_db(self) -> "AuthDatabase":
        """Return the storage bound to this profile."""
        return self

    def close(self) -> None:
        """Release the authentication database's own connection and file handle."""
        with self._lock:
            self.conn.close()
