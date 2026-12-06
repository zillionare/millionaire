"""Real-file tests for the rehearsal-only selection cutover.

Every case builds real same-directory v1 profiles and real candidate bundles
under pytest's temporary directory, restores them through the existing drill
into a brand-new private rehearsal root, then exercises the dedicated
``selection.json`` marker. No production profile, installer pointer or service
path is involved.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from quantide.migrations import rehearsal_cutover
from quantide.migrations.backup_bundle import create_profile_bundle
from quantide.migrations.initialize import initialize_v1_profile
from quantide.migrations.rehearsal_cutover import (
    RehearsalCutoverError,
    create_rehearsal_root,
    read_rehearsal_selection,
    restore_rehearsal_slot,
    select_rehearsal_slot,
)

ORDERS = {
    "alpha": ("p-alpha", "AAA", "buy", 1, "ord-alpha"),
    "beta": ("p-beta", "BBB", "sell", 2, "ord-beta"),
}


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def _same_directory_bundle(tmp_path: Path, name: str, order: tuple) -> Path:
    profile = (tmp_path / f"source-{name}" / "profile").resolve()
    profile.mkdir(mode=0o700, parents=True)
    initialize_v1_profile(profile, app_version="0.6.0")
    with closing(sqlite3.connect(profile / "quantide.db")) as connection, connection:
        connection.execute(
            "INSERT INTO app_state (id,app_home,factor_dir,strategy_dir) VALUES (1,'', '', '')"
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            order,
        )
    (profile / "models").mkdir()
    (profile / "models" / f"{name}.bin").write_bytes(name.encode())
    bundle = (tmp_path / f"bundle-{name}").resolve()
    create_profile_bundle(profile, profile, bundle)
    os.rename(profile, profile.with_name("profile-gone"))
    return bundle


def _rehearsal(tmp_path: Path) -> tuple:
    parent = (tmp_path / "parent").resolve()
    parent.mkdir()
    rehearsal = create_rehearsal_root(parent)
    alpha = _same_directory_bundle(tmp_path, "alpha", ORDERS["alpha"])
    beta = _same_directory_bundle(tmp_path, "beta", ORDERS["beta"])
    alpha_slot = restore_rehearsal_slot(rehearsal, "alpha", alpha)
    beta_slot = restore_rehearsal_slot(rehearsal, "beta", beta)
    return rehearsal, alpha, beta, alpha_slot, beta_slot


def _error(call, *args, **kwargs) -> RehearsalCutoverError:
    with pytest.raises(RehearsalCutoverError) as caught:
        call(*args, **kwargs)
    return caught.value


def test_switch_publishes_marker_and_verifies_business_rows(tmp_path):
    rehearsal, alpha, beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    alpha_before = _tree(alpha)
    beta_before = _tree(beta)
    alpha_rows = _tree(alpha_slot.config_home)
    beta_rows = _tree(beta_slot.config_home)

    first = select_rehearsal_slot(rehearsal, "alpha")
    assert first.previous is None
    assert first.slot.name == "alpha"
    assert first.slot.orders == (ORDERS["alpha"],)
    assert read_rehearsal_selection(rehearsal).name == "alpha"

    second = select_rehearsal_slot(rehearsal, "beta")
    assert second.previous == "alpha"
    assert second.slot.name == "beta"
    assert second.slot.profile_id == beta_slot.profile_id
    assert second.slot.orders == (ORDERS["beta"],)
    summary = second.summary()
    assert summary["rehearsal_only"] is True
    assert summary["complete_backup"] is False
    assert summary["restore_ready"] is False
    assert summary["production_cutover"] is False

    marker = json.loads((rehearsal.root / "selection.json").read_text(encoding="utf-8"))
    assert marker["slot"] == "beta"
    assert marker["profile_id"] == beta_slot.profile_id
    assert marker["owner"] == rehearsal.token

    # The unselected slot and both candidate bundles stay byte-identical.
    assert _tree(alpha_slot.config_home) == alpha_rows
    assert _tree(beta_slot.config_home) == beta_rows
    assert _tree(alpha) == alpha_before
    assert _tree(beta) == beta_before


def test_marker_write_failure_keeps_old_selection_and_releases_lock(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, _alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    marker_before = marker.read_bytes()
    alpha_slot_before = _tree(rehearsal.root / "alpha")
    calls = {"count": 0}

    def fail_once(descriptor, data):
        calls["count"] += 1
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rehearsal_cutover, "_write_all", fail_once)

    error = _error(select_rehearsal_slot, rehearsal, "beta")

    assert error.code == "marker_write_failed"
    assert error.stage == "marker"
    assert calls["count"] == 1
    assert marker.read_bytes() == marker_before
    assert _tree(rehearsal.root / "alpha") == alpha_slot_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert not list(rehearsal.root.glob(".selection.json.*.tmp"))

    monkeypatch.undo()
    recovered = select_rehearsal_slot(rehearsal, "beta")
    assert recovered.previous == "alpha"
    assert recovered.slot.profile_id == beta_slot.profile_id


def test_foreign_root_and_foreign_marker_are_refused(tmp_path):
    parent = (tmp_path / "foreign-parent").resolve()
    parent.mkdir()
    foreign = parent / "rehearsal-foreign"
    foreign.mkdir()

    from dataclasses import replace

    rehearsal, *_ = _rehearsal(tmp_path)
    forged = replace(rehearsal, root=foreign, canonical=foreign)
    assert _error(read_rehearsal_selection, forged).code == "root_replaced"

    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["owner"] = "1" * 32
    marker.write_text(json.dumps(payload), encoding="utf-8")

    assert _error(read_rehearsal_selection, rehearsal).code == "selection_foreign"
    assert _error(select_rehearsal_slot, rehearsal, "beta").code == "selection_foreign"


def test_slot_must_stay_inside_the_owned_root(tmp_path):
    rehearsal, _alpha, _beta, _alpha_slot, _beta_slot = _rehearsal(tmp_path)

    outside = _error(restore_rehearsal_slot, rehearsal, "../escape", _alpha)
    existing = _error(restore_rehearsal_slot, rehearsal, "alpha", _alpha)
    unknown = _error(select_rehearsal_slot, rehearsal, "missing")

    assert outside.code == "invalid_slot"
    assert existing.code == "slot_exists"
    assert unknown.code == "slot_invalid"
    assert not (rehearsal.root.parent / "escape").exists()
    assert not (rehearsal.root / "selection.json").exists()


def test_marker_cannot_be_repointed_at_an_unknown_or_escaping_slot(tmp_path):
    rehearsal, _alpha, _beta, _alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    payload = json.loads(marker.read_text(encoding="utf-8"))

    payload["slot"] = "ghost"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    assert _error(read_rehearsal_selection, rehearsal).code == "slot_invalid"
    assert _error(select_rehearsal_slot, rehearsal, "beta").code == "slot_invalid"

    payload["slot"] = "../escape"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    assert _error(read_rehearsal_selection, rehearsal).code == "selection_foreign"
    assert not (rehearsal.root.parent / "escape").exists()


def _orders(profile: Path) -> tuple[tuple, ...]:
    with closing(sqlite3.connect(profile / "quantide.db")) as connection, connection:
        return tuple(
            connection.execute(
                "SELECT portfolio_id, asset, side, shares, qtoid FROM orders ORDER BY qtoid"
            ).fetchall()
        )


def test_failed_switch_keeps_old_selection_readable_and_recoverable(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    alpha_orders = _orders(alpha_slot.config_home)

    def fail_once(_descriptor, _data):
        raise OSError(5, "injected pre-switch write failure")

    monkeypatch.setattr(rehearsal_cutover, "_write_all", fail_once)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "marker_write_failed"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert _orders(alpha_slot.config_home) == alpha_orders
    assert read_rehearsal_selection(rehearsal).name == "alpha"

    recovered = select_rehearsal_slot(rehearsal, "beta")
    assert recovered.previous == "alpha"
    assert _orders(beta_slot.config_home) == (ORDERS["beta"],)


def test_held_lock_refuses_a_second_switch_without_writing(tmp_path):
    from quantide.core.kernel_lock import hold_lock

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    lock = hold_lock(rehearsal.root / ".cutover.lock", create=True)
    try:
        error = _error(select_rehearsal_slot, rehearsal, "beta")
    finally:
        lock.release()

    assert error.code == "cutover_locked"
    assert error.stage == "lock"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert select_rehearsal_slot(rehearsal, "beta").previous == "alpha"


def test_restore_into_an_owned_root_never_touches_the_other_slot(tmp_path):
    rehearsal, alpha, beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    alpha_before = _tree(alpha_slot.config_home)
    beta_before = _tree(beta)

    restored = restore_rehearsal_slot(rehearsal, "gamma", beta)

    assert restored.name == "gamma"
    assert restored.orders == (ORDERS["beta"],)
    assert _tree(alpha_slot.config_home) == alpha_before
    assert _tree(beta) == beta_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_selection_can_be_rolled_back_to_the_previous_slot(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    select_rehearsal_slot(rehearsal, "beta")
    beta_before = _tree(beta_slot.config_home)

    rollback = select_rehearsal_slot(rehearsal, "alpha")

    assert rollback.previous == "beta"
    assert rollback.slot.name == "alpha"
    assert rollback.slot.profile_id == alpha_slot.profile_id
    assert _orders(alpha_slot.config_home) == (ORDERS["alpha"],)
    assert _tree(beta_slot.config_home) == beta_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"


CRASH_CHILD = """
import json, os, sys
from pathlib import Path
from quantide.core.kernel_lock import hold_lock

root = Path(sys.argv[1])
marker = root / "selection.json"
before = marker.read_bytes()
lock = hold_lock(root / ".cutover.lock", create=True)
# Simulate a crash between staging a same-directory temp file and the atomic
# replace: a stale dotfile exists, but the marker is never half-written.
(root / ".selection.json.crash.tmp").write_bytes(b'{"partial":')
os._exit(9)
"""


def _child(tmp_path: Path, script: str, *args: str) -> int:
    import subprocess
    import sys

    path = tmp_path / "child.py"
    path.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(path), *args],
        cwd=str(Path(__file__).resolve().parents[4]),
        check=False,
    )
    return completed.returncode


def test_killed_process_leaves_marker_intact_and_lock_reacquirable(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()

    assert _child(tmp_path, CRASH_CHILD, str(rehearsal.root)) == 9

    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert _orders(alpha_slot.config_home) == (ORDERS["alpha"],)
    # The stale temp dotfile is not a selection and never shadows the marker.
    assert (rehearsal.root / ".selection.json.crash.tmp").exists()

    recovered = select_rehearsal_slot(rehearsal, "beta")
    assert recovered.previous == "alpha"
    assert read_rehearsal_selection(rehearsal).name == "beta"


LOCK_CHILD = """
import os, sys, time
from pathlib import Path
from quantide.core.kernel_lock import hold_lock

root = Path(sys.argv[1])
hold_lock(root / ".cutover.lock", create=True)
print("locked", flush=True)
time.sleep(60)
"""


def test_lock_held_by_another_process_is_refused_then_reacquired_after_kill(tmp_path):
    import subprocess
    import sys

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    path = tmp_path / "lock_child.py"
    path.write_text(LOCK_CHILD, encoding="utf-8")
    child = subprocess.Popen(
        [sys.executable, str(path), str(rehearsal.root)],
        cwd=str(Path(__file__).resolve().parents[4]),
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "locked"
        error = _error(select_rehearsal_slot, rehearsal, "beta")
        assert error.code == "cutover_locked"
        assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    finally:
        child.kill()
        child.wait()

    recovered = select_rehearsal_slot(rehearsal, "beta")
    assert recovered.previous == "alpha"


def test_marker_with_extra_fields_is_refused(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["installer_current"] = "/somewhere"
    marker.write_text(json.dumps(payload), encoding="utf-8")

    assert _error(read_rehearsal_selection, rehearsal).code == "selection_foreign"
    assert _error(select_rehearsal_slot, rehearsal, "beta").code == "selection_foreign"


def test_corrupt_candidate_is_refused_before_slot_or_marker_write(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    bundle = _same_directory_bundle(tmp_path, "gamma", ORDERS["alpha"])
    (bundle / "user_files" / "config" / "models" / "gamma.bin").write_bytes(b"tampered")

    error = _error(restore_rehearsal_slot, rehearsal, "gamma", bundle)

    assert error.code == "bundle_invalid"
    assert not (rehearsal.root / "gamma").exists()
    assert not (rehearsal.root / "selection.json").exists()


def _profile_with_order(profile: Path, order: tuple, *, app_home: str = "") -> None:
    profile.mkdir(mode=0o700, parents=True)
    initialize_v1_profile(profile, app_version="0.6.0")
    with closing(sqlite3.connect(profile / "quantide.db")) as connection, connection:
        connection.execute(
            "INSERT INTO app_state (id,app_home,factor_dir,strategy_dir) VALUES (1,?,'','')",
            (app_home,),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            order,
        )


def _same_directory_external_bundle(
    tmp_path: Path,
    name: str,
    order: tuple,
    *,
    populated: bool,
    workspace: str = "strategies",
) -> Path:
    """Build a same-directory profile with one external workspace."""
    root = (tmp_path / f"source-{name}" / "profile").resolve()
    _profile_with_order(root, order, app_home=str(root))
    external = (tmp_path / f"ext-{name}").resolve()
    external.mkdir()
    other = "factors" if workspace == "strategies" else "strategies"
    if populated:
        (external / "entry.py").write_bytes(b"VALUE = 1\n")
    (root / other).mkdir()
    (root / other / "local.py").write_bytes(b"VALUE = 2\n")
    stored = {workspace: str(external), other: str(root / other)}
    with closing(sqlite3.connect(root / "quantide.db")) as connection, connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=?, strategy_dir=? WHERE id=1",
            (stored["factors"], stored["strategies"]),
        )
    bundle = (tmp_path / f"bundle-{name}").resolve()
    create_profile_bundle(root, root, bundle)
    os.rename(root, root.with_name("profile-gone"))
    os.rename(external, external.with_name(external.name + "-gone"))
    return bundle


def _same_directory_local_bundle(tmp_path: Path, name: str, order: tuple) -> Path:
    root = (tmp_path / f"source-{name}" / "profile").resolve()
    _profile_with_order(root, order)
    for workspace in ("factors", "strategies"):
        (root / workspace).mkdir()
        (root / workspace / "entry.py").write_bytes(workspace.encode())
    with closing(sqlite3.connect(root / "quantide.db")) as connection, connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=?, strategy_dir=? WHERE id=1",
            (str(root / "factors"), str(root / "strategies")),
        )
    bundle = (tmp_path / f"bundle-{name}").resolve()
    create_profile_bundle(root, root, bundle)
    os.rename(root, root.with_name("profile-gone"))
    return bundle


def _same_directory_shared_bundle(tmp_path: Path, name: str, order: tuple) -> Path:
    root = (tmp_path / f"source-{name}" / "profile").resolve()
    _profile_with_order(root, order)
    shared = (tmp_path / f"shared-{name}").resolve()
    shared.mkdir()
    (shared / "code.py").write_bytes(b"VALUE = 3\n")
    for workspace in ("factors", "strategies"):
        (root / workspace).mkdir()
        (root / workspace / "local.py").write_bytes(b"LOCAL\n")
    with closing(sqlite3.connect(root / "quantide.db")) as connection, connection:
        connection.execute(
            "UPDATE app_state SET factor_dir=?, strategy_dir=? WHERE id=1",
            (str(shared), str(shared)),
        )
    bundle = (tmp_path / f"bundle-{name}").resolve()
    create_profile_bundle(root, root, bundle)
    os.rename(root, root.with_name("profile-gone"))
    os.rename(shared, shared.with_name(shared.name + "-gone"))
    return bundle


def _separate_bundle(tmp_path: Path, name: str, order: tuple) -> Path:
    root = (tmp_path / f"separate-{name}").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(
            "INSERT INTO app_state (id,app_home,factor_dir,strategy_dir) VALUES (1,?,'','')",
            (str(data),),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            order,
        )
    (config / "models").mkdir()
    (config / "models" / f"{name}.bin").write_bytes(name.encode())
    bundle = (tmp_path / f"bundle-separate-{name}").resolve()
    create_profile_bundle(config, data, bundle)
    os.rename(config, config.with_name("config-gone"))
    os.rename(data, data.with_name("data-gone"))
    return bundle


def _shared_bundle(tmp_path: Path, name: str, order: tuple) -> Path:
    root = (tmp_path / f"shared-{name}").resolve()
    config, data = root / "config", root / "data"
    config.mkdir(parents=True, mode=0o700)
    data.mkdir(mode=0o700)
    initialize_v1_profile(config, data_home=data, app_version="0.6.0")
    shared = (tmp_path / f"shared-ext-{name}").resolve()
    shared.mkdir()
    (shared / "code.py").write_bytes(b"VALUE = 3\n")
    (config / "factors").mkdir()
    (config / "factors" / "local.py").write_bytes(b"FACTOR_LOCAL\n")
    (config / "strategies").mkdir()
    (config / "strategies" / "local.py").write_bytes(b"STRATEGY_LOCAL\n")
    with closing(sqlite3.connect(config / "quantide.db")) as connection, connection:
        connection.execute(
            "INSERT INTO app_state (id,app_home,factor_dir,strategy_dir) VALUES (1,?,?,?)",
            (str(data), str(shared), str(shared)),
        )
        connection.execute(
            "INSERT INTO orders (portfolio_id,asset,side,shares,qtoid) VALUES (?,?,?,?,?)",
            order,
        )
    bundle = (tmp_path / f"bundle-shared-{name}").resolve()
    create_profile_bundle(config, data, bundle)
    for directory in (config, data, shared):
        os.rename(directory, directory.with_name(directory.name + "-gone"))
    return bundle


def test_post_replace_fsync_failure_rolls_back_but_durability_unconfirmed(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    alpha_orders = _orders(alpha_slot.config_home)

    def fail_fsync(_directory):
        raise OSError(5, "injected directory fsync failure")

    monkeypatch.setattr(rehearsal_cutover, "_fsync_directory", fail_fsync)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "rollback_durability_unconfirmed"
    assert error.recovery == "durability_unconfirmed"
    assert error.actual_slot == "alpha"
    # The rollback replace is visible, but neither its durability nor a
    # confirmed recovery may be claimed. The actual marker is independently read.
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "alpha"
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert _orders(alpha_slot.config_home) == alpha_orders
    assert _orders(beta_slot.config_home) == (ORDERS["beta"],)

    # The lock is reacquirable and the next switch is a normal success.
    recovered = select_rehearsal_slot(rehearsal, "beta")
    assert recovered.previous == "alpha"
    assert read_rehearsal_selection(rehearsal).name == "beta"


def test_one_shot_fsync_failure_rolls_back_confirmed(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    alpha_orders = _orders(alpha_slot.config_home)
    calls = {"count": 0}

    def fail_first_fsync(directory):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError(5, "injected forward directory fsync failure")
        original(directory)

    original = rehearsal_cutover._fsync_directory
    monkeypatch.setattr(rehearsal_cutover, "_fsync_directory", fail_first_fsync)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert calls["count"] == 2
    assert error.code == "switch_rolled_back"
    assert error.recovery == "confirmed"
    assert error.actual_slot == "alpha"
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "alpha"
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert _orders(alpha_slot.config_home) == alpha_orders


def test_post_switch_verification_failure_rolls_back_confirmed(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    alpha_orders = _orders(alpha_slot.config_home)

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "switch_rolled_back"
    assert error.recovery == "confirmed"
    assert error.actual_slot == "alpha"
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "alpha"
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert _orders(alpha_slot.config_home) == alpha_orders
    assert _orders(beta_slot.config_home) == (ORDERS["beta"],)


def test_rollback_write_failure_keeps_new_marker_and_old_rows(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    alpha_orders = _orders(alpha_slot.config_home)
    calls = {"count": 0}
    original = rehearsal_cutover._write_all

    def fail_second_write(descriptor, data):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(28, "injected rollback write failure")
        original(descriptor, data)

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_write_all", fail_second_write)
    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert calls["count"] == 2
    assert error.code == "rollback_failed"
    assert error.recovery == "failed"
    assert error.actual_slot == "beta"
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "beta"
    assert read_rehearsal_selection(rehearsal).name == "beta"
    assert _orders(alpha_slot.config_home) == alpha_orders
    assert _orders(beta_slot.config_home) == (ORDERS["beta"],)

    # The cooperative lock was released, so the next switch still works.
    recovered = select_rehearsal_slot(rehearsal, "alpha")
    assert recovered.previous == "beta"
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_rollback_fsync_failure_is_durability_unconfirmed(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    alpha_orders = _orders(alpha_slot.config_home)
    calls = {"count": 0}
    original = rehearsal_cutover._fsync_directory

    def fail_rollback_fsync(directory):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(5, "injected rollback fsync failure")
        original(directory)

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_fsync_directory", fail_rollback_fsync)
    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert calls["count"] == 2
    assert error.code == "rollback_durability_unconfirmed"
    assert error.recovery == "durability_unconfirmed"
    assert error.actual_slot == "alpha"
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "alpha"
    assert _orders(alpha_slot.config_home) == alpha_orders


def test_rollback_fsync_with_disagreeing_raw_read_is_uncertain(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, _alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    calls = {"count": 0}
    original_fsync = rehearsal_cutover._fsync_directory

    def fail_rollback_fsync(directory):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(5, "injected rollback fsync failure")
        original_fsync(directory)

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_fsync_directory", fail_rollback_fsync)
    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    monkeypatch.setattr(
        rehearsal_cutover, "_observed_slot_name", lambda _rehearsal, _receipt: "beta"
    )
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # The rollback replace is unconfirmed and the raw read does not even name
    # the old slot, so this must be uncertain, not durability-unconfirmed.
    assert error.code == "rollback_uncertain"
    assert error.recovery == "uncertain"
    assert error.actual_slot == "beta"


def test_rollback_refuses_foreign_marker_and_preserves_it(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    alpha_orders = _orders(alpha_slot.config_home)
    foreign = b"foreign-marker"

    def replace_marker_then_fail(*_args, **_kwargs):
        marker.write_bytes(foreign)
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", replace_marker_then_fail)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "unknown"
    assert marker.read_bytes() == foreign
    assert _orders(alpha_slot.config_home) == alpha_orders


def test_marker_replaced_with_identical_bytes_is_refused(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    displaced = rehearsal.root / "displaced-issued-marker"
    alpha_orders = _orders(alpha_slot.config_home)
    foreign_bytes = b"foreign-marker"

    def swap_marker_then_fail(*_args, **_kwargs):
        published = marker.read_bytes()
        os.rename(marker, displaced)
        marker.write_bytes(published)
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", swap_marker_then_fail)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # Identical JSON bytes on a new inode are not the file this run published,
    # so no confirmed recovery may be reported and the foreign marker stays.
    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "unknown"
    assert displaced.read_bytes() == marker.read_bytes()
    assert displaced.stat().st_ino != marker.stat().st_ino
    assert _orders(alpha_slot.config_home) == alpha_orders
    assert marker.read_bytes() != foreign_bytes

    # The cooperative lock was released: a later normal switch still works.
    later = select_rehearsal_slot(rehearsal, "alpha")
    assert later.previous == "beta"
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_marker_replaced_before_verification_read_is_refused(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    displaced = rehearsal.root / "displaced-issued-marker"
    alpha_orders = _orders(alpha_slot.config_home)
    original = rehearsal_cutover._publish_marker

    def publish_then_swap(rehearsal_arg, slot):
        receipt = original(rehearsal_arg, slot)
        published = marker.read_bytes()
        os.rename(marker, displaced)
        marker.write_bytes(published)
        return receipt

    monkeypatch.setattr(rehearsal_cutover, "_publish_marker", publish_then_swap)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # The verification read itself must reject a same-byte new inode before any
    # rollback decision, leaving the displaced marker and foreign bytes intact.
    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "unknown"
    assert displaced.read_bytes() == marker.read_bytes()
    assert displaced.stat().st_ino != marker.stat().st_ino
    assert _orders(alpha_slot.config_home) == alpha_orders


def test_fsync_unconfirmed_does_not_claim_ownership_of_a_swapped_marker(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    displaced = rehearsal.root / "displaced-issued-marker"
    alpha_orders = _orders(alpha_slot.config_home)
    calls = {"count": 0}
    original_fsync = rehearsal_cutover._fsync_directory

    def swap_then_fail_fsync(directory):
        calls["count"] += 1
        if calls["count"] == 1:
            published = marker.read_bytes()
            os.rename(marker, displaced)
            marker.write_bytes(published)
            raise OSError(5, "injected directory fsync failure")
        original_fsync(directory)

    monkeypatch.setattr(rehearsal_cutover, "_fsync_directory", swap_then_fail_fsync)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # The receipt from the forward publish must survive the fsync failure, and
    # a same-byte new inode must not be adopted as the published marker.
    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "unknown"
    assert displaced.stat().st_ino != marker.stat().st_ino
    assert displaced.read_bytes() == marker.read_bytes()
    assert _orders(alpha_slot.config_home) == alpha_orders


def test_marker_replaced_during_old_slot_check_is_refused(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    displaced = rehearsal.root / "displaced-issued-marker"
    alpha_orders = _orders(alpha_slot.config_home)
    original_inspect = rehearsal_cutover._inspect_slot
    alpha_inspections = {"count": 0}
    swapped = {"done": False}

    def swap_while_checking_old(rehearsal_arg, name):
        if name == "alpha":
            alpha_inspections["count"] += 1
            # The first alpha inspection reads the previous selection; the
            # second is the rollback's old-slot verification after beta was
            # published. Only that seam is the observable boundary under test.
            if alpha_inspections["count"] == 2 and not swapped["done"]:
                swapped["done"] = True
                published = marker.read_bytes()
                os.rename(marker, displaced)
                marker.write_bytes(published)
        return original_inspect(rehearsal_arg, name)

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_inspect_slot", swap_while_checking_old)
    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # The swap happens after the first receipt check but during the old-slot
    # verification, so only the final pre-replace check can catch it. The
    # rollback must refuse, keep both markers and not claim a rollback.
    assert alpha_inspections["count"] == 2
    assert swapped["done"] is True
    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "unknown"
    assert displaced.read_bytes() == marker.read_bytes()
    assert displaced.stat().st_ino != marker.stat().st_ino
    assert _orders(alpha_slot.config_home) == alpha_orders
    assert _orders(beta_slot.config_home) == (ORDERS["beta"],)

    # No stray temporary rollback file may survive the refused attempt.
    leftovers = [
        item.name
        for item in rehearsal.root.iterdir()
        if item.name.startswith(".selection.json") and item.name.endswith(".tmp")
    ]
    assert leftovers == []

    # The cooperative lock was released, so a later normal switch still works.
    later = select_rehearsal_slot(rehearsal, "alpha")
    assert later.previous == "beta"
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_diagnostic_read_never_follows_links_or_special_files(tmp_path):
    rehearsal, _alpha, _beta, _alpha_slot, beta_slot = _rehearsal(tmp_path)
    marker = rehearsal.root / "selection.json"
    displaced = rehearsal.root / "displaced-issued-marker"

    # A receipt is only usable while the marker is still that regular inode.
    receipt = rehearsal_cutover._publish_marker(rehearsal, beta_slot)
    assert rehearsal_cutover._observed_slot_name(rehearsal, receipt) == "beta"
    os.rename(marker, displaced)
    try:
        os.symlink(displaced, marker)
        assert rehearsal_cutover._observed_slot_name(rehearsal, receipt) == "unknown"
    finally:
        marker.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(marker)
        try:
            assert rehearsal_cutover._observed_slot_name(rehearsal, receipt) == "unknown"
        finally:
            marker.unlink()
    marker.write_bytes(b"x" * 9000)
    assert rehearsal_cutover._observed_slot_name(rehearsal, receipt) == "unknown"
    marker.unlink()


def test_rollback_refuses_replaced_old_slot(tmp_path, monkeypatch):
    import shutil

    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    profile = alpha_slot.config_home
    moved = profile.with_name("profile-original")

    def replace_old_then_fail(*_args, **_kwargs):
        os.rename(profile, moved)
        shutil.copytree(moved, profile)
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", replace_old_then_fail)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "beta"
    assert (profile / "quantide.db").is_file()
    assert (moved / "quantide.db").is_file()
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "beta"


def test_rollback_refuses_old_target_whose_rows_changed(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"

    def change_old_rows_then_fail(*_args, **_kwargs):
        with (
            closing(sqlite3.connect(alpha_slot.config_home / "quantide.db")) as connection,
            connection,
        ):
            connection.execute("UPDATE orders SET qtoid = 'changed' WHERE qtoid = 'ord-alpha'")
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", change_old_rows_then_fail)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # The old directory identity is intact, but its business rows no longer
    # match what was verified before the switch, so rollback is refused.
    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "beta"
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "beta"
    assert _orders(alpha_slot.config_home) == (("p-alpha", "AAA", "buy", 1, "changed"),)
    assert _orders(beta_slot.config_home) == (ORDERS["beta"],)


def test_no_previous_selection_refuses_rollback(tmp_path, monkeypatch):
    rehearsal, *_rest = _rehearsal(tmp_path)

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "beta"
    assert read_rehearsal_selection(rehearsal).name == "beta"


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows forbids renaming a directory containing an open lock handle",
)
def test_rollback_refuses_replaced_root_and_preserves_both(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    moved = rehearsal.root.with_name(rehearsal.root.name + "-moved")
    forged = b"forged-marker"

    def replace_root_then_fail(*_args, **_kwargs):
        os.rename(rehearsal.root, moved)
        rehearsal.root.mkdir(mode=0o700)
        (rehearsal.root / "selection.json").write_bytes(forged)
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", replace_root_then_fail)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "rollback_refused"
    assert error.recovery == "refused"
    assert error.actual_slot == "unknown"
    assert (rehearsal.root / "selection.json").read_bytes() == forged
    kept = json.loads((moved / "selection.json").read_text(encoding="utf-8"))
    assert kept["owner"] == rehearsal.token
    assert kept["slot"] == "beta"
    assert kept["profile_id"] == beta_slot.profile_id
    assert _orders(moved / "alpha" / "profile") == (ORDERS["alpha"],)
    assert _orders(moved / "beta" / "profile") == (ORDERS["beta"],)


def test_rollback_reread_mismatch_is_uncertain(tmp_path, monkeypatch):
    from dataclasses import replace

    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    original = rehearsal_cutover._read_published_selection

    def wrap_read(rehearsal_arg, receipt):
        slot = original(rehearsal_arg, receipt)
        if slot.name == "alpha":
            return replace(slot, orders=(("forged", "X", "buy", 1, "forged"),))
        return slot

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    monkeypatch.setattr(rehearsal_cutover, "_read_published_selection", wrap_read)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    assert error.code == "rollback_uncertain"
    assert error.recovery == "uncertain"
    assert error.actual_slot == "alpha"
    assert _orders(alpha_slot.config_home) == (ORDERS["alpha"],)

    # An uncertain rollback must still leave the marker readable and the lock
    # reacquirable for the next attempt.
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_confirmed_rollback_downgrades_when_raw_reread_disagrees(tmp_path, monkeypatch):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"

    def fail_verification(*_args, **_kwargs):
        raise rehearsal_cutover._error(
            "switch_verify_failed", "injected post-switch verification failure", stage="verify"
        )

    def disagree(_rehearsal, _receipt):
        return "beta"

    monkeypatch.setattr(rehearsal_cutover, "_require_written_selection", fail_verification)
    monkeypatch.setattr(rehearsal_cutover, "_observed_slot_name", disagree)
    error = _error(select_rehearsal_slot, rehearsal, "beta")
    monkeypatch.undo()

    # The rollback itself reread alpha, but the independent raw read disagreed,
    # so no confirmed recovery may be reported.
    assert error.code == "rollback_uncertain"
    assert error.recovery == "uncertain"
    assert error.actual_slot == "beta"
    assert json.loads(marker.read_text(encoding="utf-8"))["slot"] == "alpha"
    assert _orders(alpha_slot.config_home) == (ORDERS["alpha"],)


def test_copied_root_with_cloned_receipts_is_refused(tmp_path):
    import shutil
    from dataclasses import replace

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    clone = rehearsal.root.with_name(rehearsal.root.name + "-clone")
    shutil.copytree(rehearsal.root, clone, symlinks=True)
    assert (clone / "selection.json").read_bytes() == marker_before

    forged = replace(rehearsal, root=clone, canonical=clone)
    assert _error(read_rehearsal_selection, forged).code == "root_replaced"
    assert _error(select_rehearsal_slot, forged, "beta").code == "root_replaced"
    # The cloned marker is untouched and the real root still selects alpha.
    assert (clone / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_fully_forged_handle_for_a_cloned_tree_is_refused(tmp_path):
    import shutil

    from quantide.migrations import rehearsal_cutover as module

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    clone = rehearsal.root.with_name(rehearsal.root.name + "-full-clone")
    shutil.copytree(rehearsal.root, clone, symlinks=True)
    canonical = clone.resolve()
    info = os.lstat(canonical)

    forged = module.RehearsalRoot(
        root=clone,
        canonical=canonical,
        token=rehearsal.token,
        identity=(info.st_dev, info.st_ino),
        ancestors=module._ancestor_identities(canonical),
    )

    # Even self-consistent inode/path fields cannot mint a new issuance.
    assert _error(read_rehearsal_selection, forged).code == "root_replaced"
    assert _error(select_rehearsal_slot, forged, "beta").code == "root_replaced"
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_replaced_root_directory_is_refused(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    moved = rehearsal.root.with_name(rehearsal.root.name + "-moved")
    os.rename(rehearsal.root, moved)
    rehearsal.root.mkdir(mode=0o700)
    (rehearsal.root / "selection.json").write_bytes(b"forged")

    assert _error(read_rehearsal_selection, rehearsal).code == "root_replaced"
    assert _error(select_rehearsal_slot, rehearsal, "beta").code == "root_replaced"
    assert (rehearsal.root / "selection.json").read_bytes() == b"forged"


def test_ancestor_swap_is_refused_even_when_inode_is_unchanged(tmp_path):
    from dataclasses import replace

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    parent = rehearsal.root.parent
    moved = parent.with_name(parent.name + "-moved")
    os.rename(parent, moved)
    parent.symlink_to(moved, target_is_directory=True)

    assert _error(read_rehearsal_selection, rehearsal).code == "root_replaced"
    assert _error(select_rehearsal_slot, rehearsal, "beta").code == "root_replaced"
    # A handle naming the moved canonical path is likewise not re-adopted.
    relocated = replace(
        rehearsal,
        root=moved / rehearsal.root.name,
        canonical=moved / rehearsal.root.name,
    )
    assert _error(read_rehearsal_selection, relocated).code == "root_replaced"


def test_user_controlled_ancestor_link_cannot_host_a_rehearsal(tmp_path):
    real = (tmp_path / "real-parent").resolve()
    real.mkdir()
    alias = (tmp_path / "alias-parent").resolve()
    alias.symlink_to(real, target_is_directory=True)

    error = _error(create_rehearsal_root, alias / "nested")

    assert error.code == "parent_invalid"
    assert not (real / "nested").exists()


def test_same_directory_external_workspace_is_refused_before_any_write(tmp_path):
    cases = (
        ("empty-strategy", "strategies", False),
        ("populated-strategy", "strategies", True),
        ("empty-factor", "factors", False),
        ("populated-factor", "factors", True),
    )
    for label, workspace, populated in cases:
        case = tmp_path / label
        case.mkdir()
        rehearsal, *_rest = _rehearsal(case)
        bundle = _same_directory_external_bundle(
            case, label, ORDERS["alpha"], populated=populated, workspace=workspace
        )
        bundle_before = _tree(bundle)

        error = _error(restore_rehearsal_slot, rehearsal, "external", bundle)

        assert error.code == "workspace_unsupported", label
        assert error.stage == "layout", label
        assert not (rehearsal.root / "external").exists(), label
        assert not (rehearsal.root / "selection.json").exists(), label
        assert _tree(bundle) == bundle_before, label
        assert read_rehearsal_selection(rehearsal) is None, label


def test_separate_and_shared_layouts_are_refused_before_any_write(tmp_path):
    cases = (
        ("separate", _separate_bundle, "layout_unsupported"),
        ("shared", _same_directory_shared_bundle, "workspace_unsupported"),
        ("shared-separate", _shared_bundle, "layout_unsupported"),
    )
    for name, builder, code in cases:
        case = tmp_path / name
        case.mkdir()
        rehearsal, *_rest = _rehearsal(case)
        bundle = builder(case, name, ORDERS["alpha"])
        bundle_before = _tree(bundle)

        error = _error(restore_rehearsal_slot, rehearsal, name, bundle)

        assert error.code == code, name
        assert error.stage == "layout", name
        assert not (rehearsal.root / name).exists(), name
        assert not (rehearsal.root / "selection.json").exists(), name
        assert _tree(bundle) == bundle_before, name


def test_refused_layout_keeps_an_existing_selection_and_old_rows(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    alpha_rows = _orders(rehearsal.root / "alpha" / "profile")
    external = _same_directory_external_bundle(
        tmp_path, "ext-after", ORDERS["beta"], populated=True
    )

    error = _error(restore_rehearsal_slot, rehearsal, "blocked", external)

    assert error.code == "workspace_unsupported"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert _orders(rehearsal.root / "alpha" / "profile") == alpha_rows
    assert not (rehearsal.root / "blocked").exists()


def test_legal_same_directory_local_workspaces_still_restore(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    implicit = _same_directory_bundle(tmp_path, "implicit", ORDERS["beta"])
    local = _same_directory_local_bundle(tmp_path, "local", ORDERS["alpha"])

    implicit_slot = restore_rehearsal_slot(rehearsal, "implicit", implicit)
    local_slot = restore_rehearsal_slot(rehearsal, "local", local)

    assert implicit_slot.orders == (ORDERS["beta"],)
    assert local_slot.orders == (ORDERS["alpha"],)
    for slot in (implicit_slot, local_slot):
        assert slot.config_home == rehearsal.root / slot.name / "profile"
        assert slot.config_home == slot.data_home
    selected = select_rehearsal_slot(rehearsal, "local")
    assert selected.previous is None
    assert selected.slot.orders == (ORDERS["alpha"],)
    assert (
        rehearsal.root / "local" / "profile" / "factors" / "entry.py"
    ).read_bytes() == b"factors"
    assert (
        rehearsal.root / "local" / "profile" / "strategies" / "entry.py"
    ).read_bytes() == b"strategies"


def test_failed_root_creation_never_deletes_by_name(tmp_path, monkeypatch):
    parent = (tmp_path / "parent").resolve()
    parent.mkdir()

    def fail_after_foreign_owner(_path, _payload, _token):
        target = parent / f"rehearsal-{_token[:12]}" / ".cutover-owner.json"
        target.write_bytes(b"foreign-owner")
        raise OSError(28, "injected owner write failure")

    monkeypatch.setattr(rehearsal_cutover, "_atomic_write", fail_after_foreign_owner)
    with pytest.raises(OSError):
        create_rehearsal_root(parent)
    monkeypatch.undo()

    created = list(parent.iterdir())
    assert len(created) == 1
    # The owner path is not deleted by name: there is no reliable proof it is
    # ours, so the foreign bytes survive and the non-empty root is preserved.
    assert (created[0] / ".cutover-owner.json").read_bytes() == b"foreign-owner"


def test_failed_root_creation_removes_only_the_empty_owned_directory(tmp_path, monkeypatch):
    parent = (tmp_path / "parent").resolve()
    parent.mkdir()

    def fail(_descriptor, _data):
        raise OSError(28, "injected owner write failure")

    monkeypatch.setattr(rehearsal_cutover, "_write_all", fail)
    with pytest.raises(OSError):
        create_rehearsal_root(parent)
    monkeypatch.undo()

    assert list(parent.iterdir()) == []


def _copy_slot(source: Path, target: Path) -> None:
    import shutil

    shutil.copytree(source, target, symlinks=True)


def test_copied_slot_under_another_name_is_refused(tmp_path):
    rehearsal, _alpha, _beta, _alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    beta_before = _tree(beta_slot.config_home)
    _copy_slot(rehearsal.root / "beta", rehearsal.root / "unissued")

    assert (rehearsal.root / "unissued" / ".slot.json").is_file()
    error = _error(select_rehearsal_slot, rehearsal, "unissued")

    assert error.code == "slot_unissued"
    assert error.stage == "slot"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    # The copied slot and the real slot are both left untouched.
    assert _tree(rehearsal.root / "unissued" / "profile") == beta_before
    assert _tree(beta_slot.config_home) == beta_before


def test_copied_slot_under_the_same_name_is_refused(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    # Keep the original slot alive outside rehearsal.root so ext4/APFS cannot
    # immediately recycle its directory and marker inodes into the copy.
    os.rename(rehearsal.root / "beta", tmp_path / "beta-moved")
    _copy_slot(rehearsal.root / "alpha", rehearsal.root / "beta")

    error = _error(select_rehearsal_slot, rehearsal, "beta")

    assert error.code == "slot_replaced"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert (rehearsal.root / "beta" / ".slot.json").is_file()


def test_swapped_inner_profile_directory_is_refused(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    slot = rehearsal.root / "beta"
    profile = slot / "profile"
    moved = slot / "profile-moved"
    os.rename(profile, moved)
    _copy_slot(moved, profile)

    error = _error(select_rehearsal_slot, rehearsal, "beta")

    assert error.code == "slot_replaced"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    assert (profile / "quantide.db").is_file()
    assert (moved / "quantide.db").is_file()


def test_receipt_published_but_slot_not_issued_is_refused(tmp_path, monkeypatch):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    bundle = _same_directory_bundle(tmp_path, "late", ORDERS["beta"])
    original = rehearsal_cutover._inspect_slot

    def fail_after_receipt(*_args, **_kwargs):
        raise OSError(5, "injected failure after receipt publish")

    monkeypatch.setattr(rehearsal_cutover, "_inspect_slot", fail_after_receipt)
    with pytest.raises(OSError):
        restore_rehearsal_slot(rehearsal, "late", bundle)
    monkeypatch.setattr(rehearsal_cutover, "_inspect_slot", original)

    # The receipt exists on disk, but the slot was never issued.
    assert (rehearsal.root / "late" / ".slot.json").is_file()
    error = _error(select_rehearsal_slot, rehearsal, "late")

    assert error.code == "slot_unissued"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_issued_slots_still_switch_and_roll_back(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)

    first = select_rehearsal_slot(rehearsal, "beta")
    second = select_rehearsal_slot(rehearsal, "alpha")

    assert first.slot.name == "beta" and first.slot.profile_id == beta_slot.profile_id
    assert second.previous == "beta"
    assert second.slot.profile_id == alpha_slot.profile_id
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_slot_receipt_fsync_failure_is_not_issued(tmp_path, monkeypatch):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    bundle = _same_directory_bundle(tmp_path, "fsync", ORDERS["beta"])

    def fail_fsync(_directory):
        raise OSError(5, "injected slot receipt fsync failure")

    monkeypatch.setattr(rehearsal_cutover, "_fsync_directory", fail_fsync)
    error = _error(restore_rehearsal_slot, rehearsal, "fsync", bundle)
    monkeypatch.undo()

    assert error.code == "slot_durability_unconfirmed"
    # The receipt may already be published, but no issuance was recorded.
    assert (rehearsal.root / "fsync" / ".slot.json").is_file()
    assert _error(select_rehearsal_slot, rehearsal, "fsync").code == "slot_unissued"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"


def test_handoff_replacement_before_slot_receipt_is_refused(tmp_path, monkeypatch):
    import shutil

    from quantide.migrations import restore_drill

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    bundle = _same_directory_bundle(tmp_path, "handoff", ORDERS["beta"])
    slot = rehearsal.root / "handoff"
    moved = rehearsal.root / "handoff-moved"
    original = restore_drill._restore_with_ownership

    def swap_at_handoff(bundle_root, sandbox):
        profile, ownership = original(bundle_root, sandbox)
        os.rename(sandbox, moved)
        shutil.copytree(moved, sandbox)
        return profile, ownership

    monkeypatch.setattr(rehearsal_cutover, "_restore_with_ownership", swap_at_handoff)
    error = _error(restore_rehearsal_slot, rehearsal, "handoff", bundle)

    assert error.code == "slot_replaced"
    assert not (slot / ".slot.json").exists()
    assert _error(select_rehearsal_slot, rehearsal, "handoff").code == "slot_unissued"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    # Both the moved original and the byte-identical replacement are preserved.
    assert (moved / "profile" / "quantide.db").is_file()
    assert (slot / "profile" / "quantide.db").is_file()


def test_handoff_replacement_after_slot_receipt_is_refused(tmp_path, monkeypatch):
    import shutil

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    bundle = _same_directory_bundle(tmp_path, "after-receipt", ORDERS["beta"])
    slot = rehearsal.root / "after-receipt"
    moved = rehearsal.root / "after-receipt-moved"
    original = rehearsal_cutover._atomic_write
    swapped = {"done": False}

    def swap_after_receipt(path, payload, token):
        original(path, payload, token)
        if path.name == ".slot.json" and not swapped["done"]:
            os.rename(slot, moved)
            shutil.copytree(moved, slot)
            swapped["done"] = True

    monkeypatch.setattr(rehearsal_cutover, "_atomic_write", swap_after_receipt)
    error = _error(restore_rehearsal_slot, rehearsal, "after-receipt", bundle)
    monkeypatch.undo()

    assert error.code == "slot_replaced"
    assert swapped["done"] is True
    assert _error(select_rehearsal_slot, rehearsal, "after-receipt").code == "slot_unissued"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
    # The receipt landed in the moved original; no foreign receipt is written
    # into the replacement beyond what the copy itself contains.
    assert (moved / ".slot.json").is_file()
    assert (slot / ".slot.json").is_file()


def test_issued_slot_identity_is_checked_before_reading_content(tmp_path, monkeypatch):
    import shutil

    rehearsal, _alpha, _beta, _alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    profile = beta_slot.config_home
    moved = profile.with_name("profile-original")
    os.rename(profile, moved)
    shutil.copytree(moved, profile)

    original = rehearsal_cutover._inspect_profile

    def fail_only_for_beta(target):
        if target == profile:
            raise AssertionError("content read before identity check")
        return original(target)

    monkeypatch.setattr(rehearsal_cutover, "_inspect_profile", fail_only_for_beta)
    error = _error(select_rehearsal_slot, rehearsal, "beta")

    assert error.code == "slot_replaced"
    monkeypatch.setattr(rehearsal_cutover, "_inspect_profile", original)
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert read_rehearsal_selection(rehearsal).name == "alpha"
