"""Guard release removes only objects it can prove this call created.

File names alone are never ownership: another participant may place a normal
``.session-key`` or an empty lock file in a directory the guard created. Those
must survive release byte-exactly. The diagnostic PID is removed only when this
guard created it, the path still names that inode and the bytes are unchanged;
the directory is removed only when this call created it and it is empty.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from quantide.core.instance_guard import acquire_instance_guard


def _tree(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


def test_guard_keeps_foreign_session_key_in_a_directory_it_created(
    tmp_path: Path,
) -> None:
    """A foreign session key placed after acquisition is not guard scaffolding."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"
    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=False)
    try:
        session = config / ".session-key"
        session.write_bytes(b"foreign-session-secret")
        foreign_lock = config / ".session-key.lock"
        foreign_lock.write_bytes(b"")
    finally:
        guard.release()

    assert session.read_text(encoding="utf-8") == "foreign-session-secret"
    assert foreign_lock.read_bytes() == b""
    assert config.is_dir()
    assert not pid.exists()
    # The guard's own empty instance lock is removed with its creation credential.
    assert not (config / ".quantide.pid.lock").exists()


def test_guard_preserves_preexisting_files_and_an_empty_lock(tmp_path: Path) -> None:
    """A pre-existing directory and its exact bytes are left untouched."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "keep.txt").write_text("keep-me", encoding="utf-8")
    (config / ".quantide.pid.lock").write_bytes(b"")
    pid = config / ".quantide.pid"
    before = _tree(config)

    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=False)
    guard.release()

    assert _tree(config) == before
    assert not pid.exists()


def test_guard_removes_a_created_directory_only_when_it_is_empty(
    tmp_path: Path,
) -> None:
    """With nothing left behind, the directory created by this call is removed."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"

    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=False)
    guard.release()

    assert not config.exists()


def test_guard_keeps_a_replaced_pid_file(tmp_path: Path) -> None:
    """A replaced PID inode is a foreign object, even with the same name."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"
    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=True)
    try:
        assert pid.read_text(encoding="utf-8") == str(os.getpid())
        replacement = tmp_path / "replacement.pid"
        replacement.write_text("foreign-pid", encoding="utf-8")
        os.replace(replacement, pid)
    finally:
        guard.release()

    assert pid.read_text(encoding="utf-8") == "foreign-pid"


def test_guard_keeps_a_pid_whose_bytes_it_did_not_write(tmp_path: Path) -> None:
    """Even the same inode is not ours when its content was replaced."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"
    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=True)
    try:
        pid.write_text("foreign-pid", encoding="utf-8")
    finally:
        guard.release()

    assert pid.read_text(encoding="utf-8") == "foreign-pid"


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows cannot rmtree a directory containing an open locked file",
)
def test_guard_does_not_clean_a_replaced_created_directory(tmp_path: Path) -> None:
    """A directory swapped to another inode must not be removed or emptied."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"
    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=True)
    try:
        shutil.rmtree(config)
        config.mkdir()
        (config / ".session-key").write_text("foreign", encoding="utf-8")
        (config / ".quantide.pid.lock").write_bytes(b"")
    finally:
        guard.release()

    assert config.is_dir()
    assert (config / ".session-key").read_text(encoding="utf-8") == "foreign"
    assert (config / ".quantide.pid.lock").read_bytes() == b""


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows cannot rmtree a directory containing an open locked file",
)
def test_guard_keeps_a_replaced_empty_directory(tmp_path: Path) -> None:
    """The identity check prevents deleting a new empty directory by path."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"
    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=False)
    try:
        shutil.rmtree(config)
        config.mkdir()
    finally:
        guard.release()

    assert config.is_dir()


def test_guard_failure_release_frees_the_same_path(tmp_path: Path) -> None:
    """A released guard lets the next holder acquire the same exact lock."""
    config = tmp_path / "config"
    pid = config / ".quantide.pid"
    guard = acquire_instance_guard(pid, "Millionaire", publish_pid=False)
    guard.release()

    again = acquire_instance_guard(pid, "Millionaire", publish_pid=False)
    again.release()

    assert not config.exists()
