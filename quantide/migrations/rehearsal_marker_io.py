"""Bounded, owner-checked file primitives for the rehearsal cutover.

These helpers only touch paths the caller has already proven live inside a
process-owned rehearsal root. Each write captures the ``(st_dev, st_ino)`` of
the exact temporary descriptor it created, so later verification can compare
against a real creation-time receipt rather than a post-hoc path lookup. Reads
are deliberately small, non-blocking and link-free: a missing file, symlink,
directory, FIFO, device or oversized file all read as ``None``.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


class PublishUnconfirmed(Exception):
    """The atomic replace succeeded but the directory fsync did not."""

    def __init__(self, identity: tuple[int, int]):
        super().__init__("published but directory fsync failed")
        self.identity = identity


@dataclass(frozen=True)
class PublishedReceipt:
    """Creation-time identity of a file this run actually published.

    ``identity`` is the ``(st_dev, st_ino)`` pair captured from the exact
    temporary descriptor renamed into place; ``payload`` is the exact bytes
    written. A post-hoc lstat, a copied receipt or identical JSON bytes are
    never treated as proof of ownership.
    """

    identity: tuple[int, int]
    payload: bytes


class MarkerUnconfirmed(Exception):
    """The marker replace succeeded but its directory entry is not durable."""

    def __init__(self, receipt: PublishedReceipt):
        super().__init__("marker replaced but directory fsync failed")
        self.receipt = receipt


def atomic_write(
    path: Path,
    payload: bytes,
    token: str,
    *,
    write_all: Callable[[int, bytes], None],
    fsync_directory: Callable[[Path], None],
    remove_owned: Callable[[Path, os.stat_result | None], None],
    before_replace: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Write atomically and return the published file's creation identity.

    The ``(st_dev, st_ino)`` pair comes from ``fstat`` on the exact temporary
    descriptor renamed into place, so it is a real creation-time receipt rather
    than a post-hoc path lookup. On a directory fsync failure after the replace,
    :class:`PublishUnconfirmed` still carries that identity because the path may
    already name the new bytes.

    ``before_replace`` runs after the temporary file is written and fsynced but
    immediately before ``os.replace``. It is a final, non-atomic re-check (not a
    compare-and-swap); if it raises, only this run's temporary file is removed
    and the current target is left untouched.
    """
    directory = path.parent
    suffix = f"{token[:12]}-{secrets.token_hex(4)}"
    temp = directory / f".{path.name}.{suffix}.tmp"
    temp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    temp_flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(temp, temp_flags, 0o600)
    identity = os.fstat(descriptor)
    created = (identity.st_dev, identity.st_ino)
    try:
        write_all(descriptor, payload)
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        remove_owned(temp, identity)
        raise
    os.close(descriptor)
    if before_replace is not None:
        try:
            before_replace()
        except BaseException:
            remove_owned(temp, identity)
            raise
    try:
        os.replace(temp, path)
    except OSError:
        remove_owned(temp, identity)
        raise
    try:
        fsync_directory(directory)
    except OSError as error:
        # The replace already succeeded: the path may name the new bytes while
        # their directory entry is not yet durable.
        raise PublishUnconfirmed(created) from error
    return created


def remove_owned(path: Path, identity: os.stat_result | None) -> None:
    """Unlink only when the current file is provably the one this run created."""
    if identity is None:
        return
    try:
        current = os.lstat(path)
    except OSError:
        return
    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
        return
    if stat.S_ISREG(current.st_mode):
        try:
            os.unlink(path)
        except OSError:
            pass


def remove_owned_dir(path: Path, identity: tuple[int, int]) -> None:
    """Remove only the still-identical, still-empty directory this run created."""
    try:
        current = os.lstat(path)
    except OSError:
        return
    if (current.st_dev, current.st_ino) != identity or stat.S_ISLNK(current.st_mode):
        return
    if not stat.S_ISDIR(current.st_mode):
        return
    try:
        os.rmdir(path)
    except OSError:
        pass


def read_regular_file(path: Path, *, max_bytes: int) -> tuple[bytes, tuple[int, int]] | None:
    """Read a bounded regular file without following links or blocking.

    Returns ``None`` for a missing path, a symlink, a directory, a special
    file, an oversized file or any read error. The open is ``O_NOFOLLOW`` and
    ``O_NONBLOCK``; the descriptor is ``fstat``-ed before any read so a FIFO or
    device cannot block the caller.
    """
    if path.is_symlink():
        return None
    flags = os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        data = read_bounded_bytes(descriptor, max_bytes)
        if data is None:
            return None
        return data, (info.st_dev, info.st_ino)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def encode(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def load_json(path: Path, *, max_bytes: int) -> dict[str, object] | None:
    observed = read_regular_file(path, max_bytes=max_bytes)
    if observed is None:
        return None
    try:
        payload = json.loads(observed[0].decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def read_bounded_bytes(descriptor: int, max_bytes: int) -> bytes | None:
    data = bytearray()
    while len(data) <= max_bytes:
        chunk = os.read(descriptor, max_bytes + 1 - len(data))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
    return None
