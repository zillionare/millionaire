"""Minimal, rehearsal-only durable stage record (diagnostic, not a credential).

A crash-recovery assessment may want to know which publish seam a previous
process reached. This module writes and reads one small JSON record with the
same atomic-write discipline as the selection marker (same-directory temporary
file, file fsync, atomic replace, directory fsync).

Important limits, stated deliberately:

- The record is **diagnostic evidence only**. It is a plain copyable file, so it
  can be forged, replayed or copied with a tree. It never authorizes a rebuild,
  never re-signs a process-local handle and never by itself turns a crash state
  into a confirmed recovery.
- A successful process exit is not a power-loss test. These tests can show that
  a record survives an ordinary process exit, not that it survives an abrupt
  power cut; power-loss semantics are not proven here.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from quantide.migrations import rehearsal_marker_io as _marker_io

STAGE_SCOPE = "profile_rehearsal_cutover_stage"
STAGE_VERSION = 1
STAGE_FILE = ".cutover-stage.json"
STAGES = frozenset({"before_replace", "after_replace"})
_STAGE_KEYS = frozenset({"scope", "version", "stage", "slot", "profile_id"})
_SLOT_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_STAGE_MAX_BYTES = 4096


@dataclass(frozen=True)
class StageRecord:
    """One diagnostic record of the publish seam a rehearsal process reached."""

    stage: str
    slot: str
    profile_id: str


def write_stage_record(root: str | Path, record: StageRecord, *, token: str | None = None) -> None:
    """Atomically write one diagnostic stage record under ``root``.

    Rejects an unknown stage, an invalid slot name or an empty profile id. The
    write is fsynced at file and directory level like the marker; the resulting
    record is still not a credential.
    """
    _require_record(record)
    payload = _marker_io.encode(
        {
            "scope": STAGE_SCOPE,
            "version": STAGE_VERSION,
            "stage": record.stage,
            "slot": record.slot,
            "profile_id": record.profile_id,
        }
    )
    _marker_io.atomic_write(
        Path(root) / STAGE_FILE,
        payload,
        token or secrets.token_hex(8),
        write_all=_marker_io.write_all,
        fsync_directory=_marker_io.fsync_directory,
        remove_owned=_marker_io.remove_owned,
    )


def read_stage_record(root: str | Path) -> StageRecord | None:
    """Read one bounded, well-formed stage record, or ``None``.

    A missing file, a symlink, a special or oversized file, foreign JSON or any
    contract mismatch all read as ``None``. The caller must still treat a
    non-``None`` record as diagnostic only.
    """
    payload = _marker_io.load_json(Path(root) / STAGE_FILE, max_bytes=_STAGE_MAX_BYTES)
    if payload is None or set(payload) != _STAGE_KEYS:
        return None
    if payload.get("scope") != STAGE_SCOPE or payload.get("version") != STAGE_VERSION:
        return None
    stage = payload.get("stage")
    slot = payload.get("slot")
    profile_id = payload.get("profile_id")
    if stage not in STAGES:
        return None
    if not isinstance(slot, str) or _SLOT_NAME.fullmatch(slot) is None:
        return None
    if not isinstance(profile_id, str) or not profile_id:
        return None
    return StageRecord(stage=stage, slot=slot, profile_id=profile_id)


def _require_record(record: StageRecord) -> None:
    if record.stage not in STAGES:
        raise ValueError(f"unknown stage: {record.stage!r}")
    if _SLOT_NAME.fullmatch(record.slot) is None:
        raise ValueError(f"invalid slot name: {record.slot!r}")
    if not record.profile_id:
        raise ValueError("empty profile id")


__all__ = [
    "STAGE_FILE",
    "STAGE_SCOPE",
    "STAGE_VERSION",
    "STAGES",
    "StageRecord",
    "read_stage_record",
    "write_stage_record",
]
