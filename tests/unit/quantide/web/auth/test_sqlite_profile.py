"""Authentication must share SQLite's process-local lock state with the application."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

from quantide.web.auth.database import AuthDatabase
from quantide.web.auth.repository import UserRepository


def test_auth_and_app_writes_share_sqlite_locking(tmp_path):
    path = tmp_path / "quantide.db"
    auth = AuthDatabase(path)
    try:
        repo = UserRepository(auth.initialize_auth_tables())
        assert isinstance(auth.conn, sqlite3.Connection)
        user = repo.create("fixture", "testing@example.invalid", "fixture-password")
        with sqlite3.connect(path) as setup:
            setup.execute("CREATE TABLE progress (step INTEGER)")
            assert setup.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        setup.close()
        start = threading.Barrier(2, timeout=10)

        def app_writer():
            conn = sqlite3.connect(path, timeout=10, isolation_level=None)
            try:
                start.wait()
                for step in range(50):
                    conn.execute("INSERT INTO progress VALUES (?)", (step,))
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(app_writer)
            start.wait()
            for step in range(50):
                assert repo.update(user.id, last_login=str(step))
            future.result(timeout=15)
        assert repo.get_by_id(user.id).last_login == "49"
        assert auth.conn.execute("SELECT count(*) FROM progress").fetchone()[0] == 50
        assert auth.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        auth.close()


def test_auth_reopen_preserves_account_and_does_not_log_hash(tmp_path, capsys):
    path = tmp_path / "quantide.db"
    auth = AuthDatabase(path)
    try:
        repo = UserRepository(auth.initialize_auth_tables())
        user = repo.create("alice", "alice@example.invalid", "example-password")
        assert repo.update(user.id, active=False)
        assert repo.authenticate("alice", "example-password") is None
        assert repo.update(user.id, active=True)
    finally:
        auth.close()
    reopened = AuthDatabase(path)
    try:
        repo = UserRepository(reopened.initialize_auth_tables())
        assert repo.authenticate("alice", "example-password").id == user.id
        assert repo.get_by_id(user.id).password == user.password
        assert user.password not in capsys.readouterr().out
        assert repo.delete(user.id)
        assert repo.get_by_id(user.id) is None
    finally:
        reopened.close()
