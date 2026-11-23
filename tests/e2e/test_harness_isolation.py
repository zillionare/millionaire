"""Both e2e app harnesses must restore the process-global SQLite singleton.

The sessions rebind ``db`` to their own temporary ``quantide.db``; if they did
not restore the caller's database on exit, every later test in the same process
would silently read the harness database (or a deleted temporary file).  These
were originally covered by demo-bundle tests, which were unrelated to the
behaviour under test.
"""

from __future__ import annotations

from pathlib import Path

from quantide.data.sqlite import db
from tests.e2e.support.init_wizard_session import init_wizard_e2e_session
from tests.e2e.support.sqlite_state import capture_sqlite_state, restore_sqlite_state
from tests.e2e.support.system_settings_session import system_settings_e2e_session


def _assert_restored(session_factory, tmp_path: Path) -> None:
    before = capture_sqlite_state()
    outer = tmp_path / "outer.db"
    db.init(outer)
    try:
        with session_factory():
            assert Path(db.db_path).name == "quantide.db"
        assert Path(db.db_path) == outer
        assert db["app_state"].count >= 0
    finally:
        restore_sqlite_state(before)


def test_init_wizard_session_restores_outer_database(tmp_path: Path) -> None:
    _assert_restored(init_wizard_e2e_session, tmp_path)


def test_system_settings_session_restores_outer_database(tmp_path: Path) -> None:
    _assert_restored(system_settings_e2e_session, tmp_path)
