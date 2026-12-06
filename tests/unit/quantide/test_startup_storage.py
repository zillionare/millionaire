"""Web startup refuses incompatible storage before any write or business side effect."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from quantide.app_factory import create_app
from quantide.data.schema_guard import StorageState
from quantide.data.sqlite import db
from quantide.migrations import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    initialize_v1_profile,
    inspect_production_profile,
)
from quantide.migrations.manifests import new_profile_id
from quantide.migrations.startup import StartupStorageError

DATABASE_FILE_NAME = "quantide.db"


def _profile(tmp_path: Path) -> tuple[Path, Path]:
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir(parents=True)
    data_home.mkdir()
    initialize_v1_profile(config_home, data_home=data_home)
    return config_home, data_home


def _inspect(config_home: Path, data_home: Path):
    return inspect_production_profile(
        config_home / DATABASE_FILE_NAME,
        config_manifest_path=config_home / CONFIG_MANIFEST_NAME,
        data_manifest_path=data_home / DATA_MANIFEST_NAME,
        config_dir=config_home,
        data_home=data_home,
    )


def _snapshot(*roots: Path) -> dict[str, bytes]:
    state: dict[str, bytes] = {}
    for root in roots:
        for item in sorted(root.rglob("*")):
            relative = f"{root.name}/{item.relative_to(root)}"
            if item.is_file():
                try:
                    state[relative] = item.read_bytes()
                except PermissionError:
                    if os.name != "nt":
                        raise
                    info = item.stat()
                    state[relative] = f"<locked:{info.st_size}:{info.st_mtime_ns}>".encode()
            else:
                state[relative] = b"<dir>"
    return state


def _close_db() -> None:
    from quantide.web.auth.manager import AuthManager

    auth = AuthManager.get_instance()
    if auth is not None:
        auth.close()
    db.close()


def _rewrite_json(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_valid_profile_boots_without_legacy_schema_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home, data_home = _profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))

    import quantide.data.sqlite as sqlite_module

    calls: list[str] = []

    def forbidden_init_tables(self, database) -> None:
        del self, database
        calls.append("called")
        raise AssertionError("_init_tables must not run for an existing v1 profile")

    monkeypatch.setattr(sqlite_module.SQLiteDB, "_init_tables", forbidden_init_tables)

    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert calls == []
    assert app is not None
    assert _inspect(config_home, data_home).state is StorageState.CURRENT
    assert not (config_home / ".quantide.pid").exists()


def test_unversioned_legacy_database_is_refused_before_writes(
    tmp_path: Path,
) -> None:
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute("CREATE TABLE legacy_fact (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(config_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    assert _snapshot(config_home) == before
    assert not (config_home / ".quantide.pid").exists()


def test_newer_database_is_refused_before_writes(tmp_path: Path) -> None:
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute("PRAGMA user_version = 2")
        connection.execute("CREATE TABLE future_fact (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(config_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.DATABASE_NEWER
    assert "v1" in caught.value.detail and "2" in caught.value.detail
    assert "备份" in caught.value.detail
    assert _snapshot(config_home) == before


def _tamper_missing_data_manifest(config_home: Path, data_home: Path) -> None:
    (data_home / DATA_MANIFEST_NAME).unlink()


def _tamper_missing_config_manifest(config_home: Path, data_home: Path) -> None:
    (config_home / CONFIG_MANIFEST_NAME).unlink()


def _tamper_mismatched_data_manifest(config_home: Path, data_home: Path) -> None:
    path = data_home / DATA_MANIFEST_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["profile_id"] = new_profile_id()
    _rewrite_json(path, payload)


def _tamper_checksum(config_home: Path, data_home: Path) -> None:
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute(
            "UPDATE schema_migrations SET checksum = ?",
            ("sha256:" + "0" * 64,),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("tamper", "expected"),
    [
        (_tamper_missing_config_manifest, StorageState.UNKNOWN),
        (_tamper_missing_data_manifest, StorageState.UNKNOWN),
        (_tamper_mismatched_data_manifest, StorageState.VERSION_TABLE_INCONSISTENT),
        (_tamper_checksum, StorageState.CHECKSUM_MISMATCH),
    ],
)
def test_incomplete_or_mismatched_profile_is_refused_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper,
    expected: StorageState,
) -> None:
    config_home, data_home = _profile(tmp_path)
    tamper(config_home, data_home)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    before = _snapshot(config_home, data_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is expected
    assert _snapshot(config_home, data_home) == before
    assert not (config_home / ".quantide.pid").exists()


def test_missing_database_with_leftover_config_manifest_is_refused(
    tmp_path: Path,
) -> None:
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    payload = {"config_version": 1}
    _rewrite_json(config_home / CONFIG_MANIFEST_NAME, payload)
    before = _snapshot(config_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert _snapshot(config_home) == before
    assert not (config_home / DATABASE_FILE_NAME).exists()


def test_provably_empty_config_home_keeps_the_fresh_entry(
    tmp_path: Path,
) -> None:
    config_home = tmp_path / "config-home"

    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert app is not None
    assert (config_home / DATABASE_FILE_NAME).is_file()
    assert (config_home / CONFIG_MANIFEST_NAME).is_file()
    assert (config_home / DATA_MANIFEST_NAME).is_file()
    assert _inspect(config_home, config_home).state is StorageState.CURRENT
    # The health snapshot must come from the post-creation verification, not
    # the fresh decision's pre-creation MISSING inspection.
    health = app.state.health
    assert health.migration_state == "CURRENT"
    assert health.version["db_schema"] == 1
    assert health.readiness is True


def test_held_profile_lock_is_refused_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent initializer holding the profile lock blocks the fresh entry."""
    from filelock import FileLock

    from quantide.migrations import PROFILE_LOCK_NAME

    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir()
    data_home.mkdir()
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    lock = FileLock(str(config_home / PROFILE_LOCK_NAME), timeout=0)
    lock.acquire()
    try:
        before = _snapshot(config_home, data_home)
        with pytest.raises(StartupStorageError) as caught:
            create_app(app_config_dir=config_home, enforce_single_instance=False)
        assert caught.value.state is StorageState.LOCKED
        assert caught.value.stage == "lock"
        assert _snapshot(config_home, data_home) == before
        assert not (config_home / DATABASE_FILE_NAME).exists()
        assert not (config_home / ".quantide.pid").exists()
    finally:
        lock.release()


def test_unmerged_wal_refuses_without_sidecar_cleanup(tmp_path: Path) -> None:
    """An unmerged sidecar is a fail-closed snapshot, not something to delete."""
    config_home, data_home = _profile(tmp_path)
    sidecar = config_home / f"{DATABASE_FILE_NAME}-wal"
    sidecar.write_bytes(b"unmerged")
    before = _snapshot(config_home, data_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.UNKNOWN
    assert _snapshot(config_home, data_home) == before
    assert sidecar.read_bytes() == b"unmerged"


def test_persisted_app_state_locates_separated_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restarted separated profile uses app_state when no env override is set."""
    config_home, data_home = _profile(tmp_path)
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute("INSERT INTO app_state (id, app_home) VALUES (1, ?)", (str(data_home),))
        connection.commit()
    finally:
        connection.close()

    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert app is not None
    assert _inspect(config_home, data_home).state is StorageState.CURRENT


def test_separated_profile_without_location_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never guess the default data home for a profile we cannot locate."""
    config_home, data_home = _profile(tmp_path)
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)
    before = _snapshot(config_home, data_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.UNKNOWN
    assert "数据目录" in caught.value.detail
    assert _snapshot(config_home, data_home) == before


def _mark_initialized(config_home: Path, data_home: Path) -> None:
    """Persist a completed wizard state that names ``data_home``."""
    from quantide.core.init_wizard_steps import WIZARD_FINAL_STEP

    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute(
            "INSERT INTO app_state (id, init_completed, init_step, app_home) VALUES (1, 1, ?, ?)",
            (WIZARD_FINAL_STEP, str(data_home)),
        )
        connection.commit()
    finally:
        connection.close()


def _app_state_home(config_home: Path) -> str | None:
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        row = connection.execute("SELECT app_home FROM app_state WHERE id = 1").fetchone()
    finally:
        connection.close()
    return None if row is None else str(row[0] or "")


def test_initialized_business_uses_verified_saved_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime initializes the startup-verified saved data home.

    A wrong ``QUANTIDE_DATA_HOME`` must not override the persisted AppState
    path that the startup guard already validated.
    """
    from types import SimpleNamespace

    from quantide import app_factory
    from quantide.data import init_data as real_init_data
    from quantide.service.registry import BrokerRegistry

    config_home, data_home = _profile(tmp_path)
    other_home = tmp_path / "environment-home"
    other_home.mkdir()
    _mark_initialized(config_home, data_home)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(other_home))

    initialized: list[Path] = []
    bootstrapped: list[object] = []
    bootstrapped_runtime: list[object] = []

    def offline_init_data(home, init_db: bool = True, **_kwargs) -> None:
        initialized.append(Path(home))
        real_init_data(home, init_db=init_db, fetch_missing=False)

    class _FakeRuntimeBootstrap:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def bootstrap(self):
            runtime = SimpleNamespace(registry=BrokerRegistry())
            bootstrapped.append(runtime)
            return runtime

    monkeypatch.setattr(app_factory, "init_data", offline_init_data)
    monkeypatch.setattr(app_factory, "RuntimeBootstrap", _FakeRuntimeBootstrap)
    monkeypatch.setattr(
        app_factory.strategy_runtime_manager,
        "bootstrap_from_runtime",
        bootstrapped_runtime.append,
    )

    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert app is not None
    assert initialized == [data_home.resolve()]
    assert len(bootstrapped) == 1
    assert bootstrapped_runtime == bootstrapped
    # The verified data home is the only market root the runtime initialized.
    assert (data_home / "data" / "bars" / "daily").is_dir()
    assert not (other_home / "data").exists()


def test_initialized_same_directory_profile_boots_on_verified_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-directory profile uses the guard's verified config home."""
    from types import SimpleNamespace

    from quantide import app_factory
    from quantide.data import init_data as real_init_data
    from quantide.migrations import initialize_v1_profile
    from quantide.service.registry import BrokerRegistry

    config_home = tmp_path / "same-home"
    config_home.mkdir()
    initialize_v1_profile(config_home)
    _mark_initialized(config_home, config_home)
    monkeypatch.delenv("QUANTIDE_DATA_HOME", raising=False)

    initialized: list[Path] = []

    def offline_init_data(home, init_db: bool = True, **_kwargs) -> None:
        initialized.append(Path(home))
        real_init_data(home, init_db=init_db, fetch_missing=False)

    class _FakeRuntimeBootstrap:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def bootstrap(self):
            return SimpleNamespace(registry=BrokerRegistry())

    monkeypatch.setattr(app_factory, "init_data", offline_init_data)
    monkeypatch.setattr(app_factory, "RuntimeBootstrap", _FakeRuntimeBootstrap)
    monkeypatch.setattr(
        app_factory.strategy_runtime_manager, "bootstrap_from_runtime", lambda _r: None
    )

    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert app is not None
    assert initialized == [config_home.resolve()]
    assert (config_home / "data" / "bars" / "daily").is_dir()


def test_initialized_business_refuses_mismatched_data_home_before_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A divergent effective settings root is refused before business startup.

    The startup guard validates ``data_home``; the simulated settings read
    returns a different root. The factory must raise (not fall back to wizard
    mode or a degraded runtime), must not call ``init_data``, task recovery or
    the runtime bootstrap, and must leave the other root and AppState untouched.
    """
    from quantide import app_factory

    config_home, data_home = _profile(tmp_path)
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    (other_home / "keep.txt").write_text("do not touch", encoding="utf-8")
    _mark_initialized(config_home, data_home)
    other_before = _snapshot(other_home)

    init_calls: list[Path] = []
    runtime_calls: list[str] = []
    recovery_calls: list[str] = []

    def forbidden_init_data(home, **_kwargs) -> None:
        init_calls.append(Path(home))
        raise AssertionError("init_data must not run for a mismatched data home")

    class _ForbiddenRuntimeBootstrap:
        def __init__(self, *_args, **_kwargs) -> None:
            runtime_calls.append("constructed")

        def bootstrap(self):
            runtime_calls.append("bootstrapped")
            raise AssertionError("runtime must not start for a mismatched data home")

    monkeypatch.setattr(app_factory, "get_data_home", lambda: str(other_home))
    monkeypatch.setattr(app_factory, "init_data", forbidden_init_data)
    monkeypatch.setattr(app_factory, "RuntimeBootstrap", _ForbiddenRuntimeBootstrap)
    monkeypatch.setattr(
        app_factory, "recover_interrupted_tasks", lambda: recovery_calls.append("recover")
    )

    try:
        with pytest.raises(StartupStorageError) as caught:
            create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert caught.value.stage == "data_home"
    assert "不一致" in caught.value.detail
    assert init_calls == []
    assert runtime_calls == []
    assert recovery_calls == []
    assert _snapshot(other_home) == other_before
    assert _app_state_home(config_home) == str(data_home)


def test_incomplete_initialization_enters_wizard_without_binding_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uninitialized profile keeps the wizard and does not init market data."""
    from quantide import app_factory

    config_home, data_home = _profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    before = _snapshot(data_home)
    init_calls: list[Path] = []

    monkeypatch.setattr(
        app_factory, "init_data", lambda home, **_kwargs: init_calls.append(Path(home))
    )

    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert app is not None
    assert init_calls == []
    assert _app_state_home(config_home) is None
    assert _snapshot(data_home) == before


def test_persisted_app_state_takes_priority_over_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The persisted data home wins, so a wrong env cannot silently re-pair."""
    config_home, data_home = _profile(tmp_path)
    other_config, other_data = _profile(tmp_path / "other")
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute("INSERT INTO app_state (id, app_home) VALUES (1, ?)", (str(other_data),))
        connection.commit()
    finally:
        connection.close()
    # The env still points at this profile's own (correct) data home. The
    # persisted value is what the running app would read, so it must be the
    # one validated, and cross-profile pairing must fail closed.
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    before = _snapshot(config_home, data_home, other_config, other_data)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert _snapshot(config_home, data_home, other_config, other_data) == before


def test_non_empty_unknown_config_home_is_refused_before_session_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown user content is not a fresh profile and must not be touched."""
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir()
    data_home.mkdir()
    (config_home / "old-facts.txt").write_text("keep me", encoding="utf-8")
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    before = _snapshot(config_home, data_home)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert caught.value.state is StorageState.UNKNOWN
    assert "未知内容" in caught.value.detail
    assert _snapshot(config_home, data_home) == before
    assert not (config_home / ".session-key").exists()
    assert not (config_home / DATABASE_FILE_NAME).exists()


def test_real_app_entry_refuses_unknown_content_before_importing_pages(
    tmp_path: Path,
) -> None:
    """`import quantide.app` refuses before page imports write a session key."""
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir()
    data_home.mkdir()
    (config_home / "old-facts.txt").write_text("keep me", encoding="utf-8")
    before = _snapshot(config_home, data_home)

    result = subprocess.run(
        [sys.executable, "-c", "import quantide.app"],
        cwd=root,
        env={
            **os.environ,
            "PYTHONUTF8": "1",
            "QUANTIDE_CONFIG_HOME": str(config_home),
            "QUANTIDE_DATA_HOME": str(data_home),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )

    assert result.returncode != 0
    assert "未知内容" in (result.stderr + result.stdout)
    assert _snapshot(config_home, data_home) == before
    assert not (config_home / ".session-key").exists()
    assert not (config_home / ".quantide.pid").exists()


def test_preopened_legacy_database_is_not_reused(tmp_path: Path) -> None:
    """An open legacy DB must still fail the live-connection guard."""
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    db_path = config_home / DATABASE_FILE_NAME
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("CREATE TABLE legacy_fact (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    # Simulate an embedding caller that opened the singleton before the app.
    db.init(db_path)
    main_before = db_path.read_bytes()
    try:
        with pytest.raises(StartupStorageError) as caught:
            create_app(app_config_dir=config_home, enforce_single_instance=False)
        # Capture while the same connection is still open: the refusal must not
        # write through the already-open legacy database.
        main_after = db_path.read_bytes()
    finally:
        _close_db()

    assert caught.value.state is StorageState.UNVERSIONED_LEGACY
    # ``db.init`` itself enables WAL, so only the database payload written by
    # the refused startup and the absence of app-level side effects are asserted.
    assert main_after == main_before
    assert not (config_home / ".session-key").exists()
    assert not (config_home / CONFIG_MANIFEST_NAME).exists()
    assert not (config_home / ".quantide.pid").exists()


def test_preopened_profile_with_corrupt_manifest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing an open valid DB does not bypass manifest pairing."""
    config_home, data_home = _profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    db.open_existing(config_home / DATABASE_FILE_NAME)
    try:
        path = data_home / DATA_MANIFEST_NAME
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["profile_id"] = new_profile_id()
        _rewrite_json(path, payload)
        before = _snapshot(config_home, data_home)
        with pytest.raises(StartupStorageError) as caught:
            create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert caught.value.state is StorageState.VERSION_TABLE_INCONSISTENT
    assert _snapshot(config_home, data_home) == before


def test_preopened_valid_profile_is_reused_after_live_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely CURRENT live connection may still be reused in-process."""
    config_home, data_home = _profile(tmp_path)
    monkeypatch.setenv("QUANTIDE_DATA_HOME", str(data_home))
    db.open_existing(config_home / DATABASE_FILE_NAME)
    try:
        app = create_app(app_config_dir=config_home, enforce_single_instance=False)
    finally:
        _close_db()

    assert app is not None
    assert _inspect(config_home, data_home).state is StorageState.CURRENT


def test_refusal_detail_does_not_echo_manifest_identifiers(tmp_path: Path) -> None:
    config_home, data_home = _profile(tmp_path)
    path = data_home / DATA_MANIFEST_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    secret = payload["profile_id"]
    payload["profile_id"] = new_profile_id()
    _rewrite_json(path, payload)

    with pytest.raises(StartupStorageError) as caught:
        create_app(app_config_dir=config_home, enforce_single_instance=False)

    assert secret not in caught.value.detail
    assert payload["profile_id"] not in caught.value.detail


def test_real_app_entry_refuses_before_importing_page_modules(
    tmp_path: Path,
) -> None:
    """`import quantide.app` must refuse without creating a session key."""
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    config_home = tmp_path / "config-home"
    data_home = tmp_path / "data-home"
    config_home.mkdir()
    data_home.mkdir()
    connection = sqlite3.connect(config_home / DATABASE_FILE_NAME)
    try:
        connection.execute("CREATE TABLE legacy_fact (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    before = _snapshot(config_home, data_home)

    result = subprocess.run(
        [sys.executable, "-c", "import quantide.app"],
        cwd=root,
        env={
            **os.environ,
            "PYTHONUTF8": "1",
            "QUANTIDE_CONFIG_HOME": str(config_home),
            "QUANTIDE_DATA_HOME": str(data_home),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )

    assert result.returncode != 0
    assert "不支持从 v0.5 或更早版本升级" in (result.stderr + result.stdout)
    assert _snapshot(config_home, data_home) == before
    assert not (config_home / ".session-key").exists()
    assert not (config_home / ".quantide.pid").exists()
