"""Credential-free, read-only assessment of a crashed rehearsal cutover.

This module answers one narrow question after a rehearsal process died: *what is
observable on disk right now?* It never selects, never rolls back, never deletes
and never re-signs a process-local handle. The process-local issuance tables that
authorize a live cutover cannot be reconstructed in a new process, so this
assessment can never claim a confirmed recovery.

It first validates the literal root path and ancestor chain. A root that is
itself a symlink, or that sits under a user-controlled ancestor symlink, is
reported as ``unread`` without opening the link target. Only privileged platform
aliases such as ``/tmp`` and ``/var`` may be links.

Its only verdict is ``needs_review``. A readable marker is not durable proof, a
copyable ``.slot.json`` is not a credential, and a slot whose SQLite rows verify
is still only *observed*. A slot's ``profile_id`` comes from the strictly paired
real config/data manifests; the copyable value in ``.slot.json`` is reported
separately and a disagreement is flagged. The structured facts exist so an
operator or a later slice can reason about them; they do not authorize an
automatic switch.

A stage record, when present, is diagnostic only. It is a plain file that can be
copied, replayed or forged, so it is reported next to the observed facts and
never promoted to proof. These facts also cannot prove power-loss semantics: a
process exit is not an abrupt power cut.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.core.kernel_lock import LockBusy, LockUnavailable, hold_lock
from quantide.data.schema_guard import open_read_only_database
from quantide.migrations import rehearsal_marker_io as _marker_io
from quantide.migrations.initialize import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
)
from quantide.migrations.profile import paired_profile_id
from quantide.migrations.rehearsal_cutover import (
    LOCK_FILE,
    MARKER_FILE,
    MARKER_VERSION,
    REHEARSAL_CUTOVER_SCOPE,
    REHEARSAL_SLOT_SCOPE,
    ROOT_VERSION,
    SLOT_FILE,
    RehearsalCutoverError,
    _ancestor_identities,
    _inspect_profile,
)
from quantide.migrations.rehearsal_stage import StageRecord, read_stage_record
from quantide.migrations.restore_drill import SAME_PROFILE_DIRECTORY

VERDICT_NEEDS_REVIEW = "needs_review"
_MARKER_KEYS = frozenset({"scope", "version", "owner", "slot", "profile_id"})
_SLOT_KEYS = frozenset({"scope", "version", "owner", "profile_id"})
_SLOT_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_METADATA_MAX_BYTES = 4096
_ORDERS_QUERY = "SELECT portfolio_id, asset, side, shares, qtoid FROM orders ORDER BY qtoid"


@dataclass(frozen=True)
class SlotFacts:
    """What one top-level slot directory looks like without any credential.

    ``profile_id`` is the strictly paired identifier read from the real config
    and data manifests. ``metadata_profile_id`` is the copyable value found in
    ``.slot.json`` and is reported only for comparison, never as a fact.
    """

    name: str
    state: str
    profile_id: str | None
    metadata_profile_id: str | None
    orders: tuple[tuple[object, ...], ...]
    detail: str


@dataclass(frozen=True)
class CrashAssessment:
    """Read-only facts plus a deliberately non-authorizing verdict."""

    verdict: str
    marker_state: str
    observed_slot: str | None
    observed_profile_id: str | None
    slots: tuple[SlotFacts, ...]
    lock_reacquirable: bool
    stage: StageRecord | None
    stale_temporaries: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def authorizes_switch(self) -> bool:
        """A crash assessment never authorizes a select, rollback or rebuild."""
        return False

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serialisable view for an out-of-process reader."""
        return {
            "verdict": self.verdict,
            "authorizes_switch": self.authorizes_switch,
            "marker_state": self.marker_state,
            "observed_slot": self.observed_slot,
            "observed_profile_id": self.observed_profile_id,
            "slots": [
                {
                    "name": slot.name,
                    "state": slot.state,
                    "profile_id": slot.profile_id,
                    "metadata_profile_id": slot.metadata_profile_id,
                    "orders": [list(row) for row in slot.orders],
                    "detail": slot.detail,
                }
                for slot in self.slots
            ],
            "lock_reacquirable": self.lock_reacquirable,
            "stage": None
            if self.stage is None
            else {
                "stage": self.stage.stage,
                "slot": self.stage.slot,
                "profile_id": self.stage.profile_id,
            },
            "stale_temporaries": list(self.stale_temporaries),
            "reasons": list(self.reasons),
        }


def assess_crashed_cutover(root: str | Path) -> CrashAssessment:
    """Observe one rehearsal root read-only and return a review verdict.

    The literal root path and its ancestor chain are validated first. A root
    that is itself a symlink, or sits under a user-controlled ancestor symlink,
    is reported as unreadable without opening the link target: no marker, slot,
    lock or stage file is read. Privileged platform aliases such as ``/tmp`` and
    ``/var`` remain accepted, and a copied real tree is still observed (without
    any credential). No file is created, changed or removed.
    """
    base = Path(root)
    problem = _root_path_problem(base)
    if problem is not None:
        return _unread_assessment(problem)
    marker_state, observed_slot, observed_profile_id = _read_marker(base)
    slots = _read_slots(base)
    lock_ok = _probe_lock(base)
    stage = read_stage_record(base)
    temporaries = _stale_temporaries(base)
    reasons = _reasons(
        marker_state=marker_state,
        observed_slot=observed_slot,
        observed_profile_id=observed_profile_id,
        slots=slots,
        lock_ok=lock_ok,
        stage=stage,
        temporaries=temporaries,
    )
    return CrashAssessment(
        verdict=VERDICT_NEEDS_REVIEW,
        marker_state=marker_state,
        observed_slot=observed_slot,
        observed_profile_id=observed_profile_id,
        slots=slots,
        lock_reacquirable=lock_ok,
        stage=stage,
        stale_temporaries=temporaries,
        reasons=reasons,
    )


def _unread_assessment(problem: str) -> CrashAssessment:
    """Return a controlled unknown result without touching the link target."""
    return CrashAssessment(
        verdict=VERDICT_NEEDS_REVIEW,
        marker_state="unread",
        observed_slot=None,
        observed_profile_id=None,
        slots=(),
        lock_reacquirable=False,
        stage=None,
        stale_temporaries=(),
        reasons=(
            "process_local_credentials_unavailable",
            "assessment_never_selects_or_rolls_back",
            "assessment_never_reads_through_links",
            problem,
            "lock_not_probed",
        ),
    )


def _root_path_problem(root: Path) -> str | None:
    """Validate the literal root and ancestor chain without reading the target.

    Reuses the cutover module's ancestor rule: only privileged platform aliases
    may be links. The root itself must be a real directory, never a symlink.
    """
    if "\x00" in str(root) or not root.is_absolute():
        return "root_path_invalid"
    if any(part == ".." for part in root.parts):
        return "root_path_invalid"
    try:
        info = os.lstat(root)
    except OSError:
        return "root_missing"
    if stat.S_ISLNK(info.st_mode):
        return "root_is_symlink"
    if not stat.S_ISDIR(info.st_mode):
        return "root_not_directory"
    try:
        external_runtime_path(root)
    except (OSError, RuntimeError, ValueError):
        return "root_inside_source_checkout"
    try:
        _ancestor_identities(root)
    except RehearsalCutoverError:
        return "root_ancestor_symlink"
    return None


def _reasons(
    *,
    marker_state: str,
    observed_slot: str | None,
    observed_profile_id: str | None,
    slots: tuple[SlotFacts, ...],
    lock_ok: bool,
    stage: StageRecord | None,
    temporaries: tuple[str, ...],
) -> tuple[str, ...]:
    reasons = [
        "process_local_credentials_unavailable",
        "readable_is_not_durable",
        "assessment_never_selects_or_rolls_back",
    ]
    if marker_state != "valid":
        reasons.append(f"marker_{marker_state}")
    else:
        reasons.extend(_marker_slot_reasons(observed_slot, observed_profile_id, slots))
    reasons.extend(_slot_metadata_reasons(slots))
    _stage_reasons(reasons, stage, marker_state, observed_slot, observed_profile_id)
    if not lock_ok:
        reasons.append("lock_not_reacquirable")
    if temporaries:
        reasons.append("stale_temporaries_present")
    return tuple(reasons)


def _stage_reasons(
    reasons: list[str],
    stage: StageRecord | None,
    marker_state: str,
    observed_slot: str | None,
    observed_profile_id: str | None,
) -> None:
    if stage is None:
        reasons.append("stage_record_absent")
        return
    reasons.append("stage_record_is_diagnostic_only")
    if marker_state == "valid" and (
        stage.slot != observed_slot or stage.profile_id != observed_profile_id
    ):
        reasons.append("stage_record_differs_from_observed_facts")


def _slot_metadata_reasons(slots: tuple[SlotFacts, ...]) -> list[str]:
    """Report copyable ``.slot.json`` ids that disagree with the real manifests."""
    return [
        f"slot_metadata_profile_mismatch:{slot.name}"
        for slot in slots
        if slot.state == "current" and slot.metadata_profile_id != slot.profile_id
    ]


def _marker_slot_reasons(
    observed_slot: str | None,
    observed_profile_id: str | None,
    slots: tuple[SlotFacts, ...],
) -> list[str]:
    facts = {slot.name: slot for slot in slots}
    observed = facts.get(observed_slot or "")
    if observed is None:
        return ["marker_slot_absent"]
    if observed.state != "current":
        return ["marker_slot_invalid"]
    if observed.profile_id != observed_profile_id:
        return ["marker_profile_mismatch"]
    return []


def _read_marker(root: Path) -> tuple[str, str | None, str | None]:
    marker = root / MARKER_FILE
    if not os.path.lexists(marker):
        return "absent", None, None
    payload = _marker_io.load_json(marker, max_bytes=_METADATA_MAX_BYTES)
    if payload is None or set(payload) != _MARKER_KEYS:
        return "foreign", None, None
    owner = payload.get("owner")
    if not isinstance(owner, str) or not owner:
        return "foreign", None, None
    if payload.get("scope") != REHEARSAL_CUTOVER_SCOPE or payload.get("version") != MARKER_VERSION:
        return "foreign", None, None
    slot = payload.get("slot")
    profile_id = payload.get("profile_id")
    if not isinstance(slot, str) or _SLOT_NAME.fullmatch(slot) is None:
        return "foreign", None, None
    if not isinstance(profile_id, str) or not profile_id:
        return "foreign", None, None
    return "valid", slot, profile_id


def _read_slots(root: Path) -> tuple[SlotFacts, ...]:
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return ()
    facts = (facts for facts in (_read_slot(entry) for entry in entries) if facts)
    return tuple(facts)


def _read_slot(slot: Path) -> SlotFacts | None:
    if _SLOT_NAME.fullmatch(slot.name) is None or _not_directory(slot):
        return None
    metadata = _marker_io.load_json(slot / SLOT_FILE, max_bytes=_METADATA_MAX_BYTES)
    if metadata is None or set(metadata) != _SLOT_KEYS:
        return SlotFacts(slot.name, "invalid", None, None, (), "slot metadata missing")
    if metadata.get("scope") != REHEARSAL_SLOT_SCOPE or metadata.get("version") != ROOT_VERSION:
        return SlotFacts(slot.name, "invalid", None, None, (), "slot metadata foreign")
    metadata_id = metadata.get("profile_id")
    if not isinstance(metadata_id, str) or not metadata_id:
        return SlotFacts(slot.name, "invalid", None, None, (), "slot profile id missing")
    owner = metadata.get("owner")
    if not isinstance(owner, str) or not owner:
        return SlotFacts(slot.name, "invalid", None, metadata_id, (), "slot owner missing")
    profile = slot / SAME_PROFILE_DIRECTORY
    if _not_directory(profile):
        return SlotFacts(slot.name, "invalid", None, metadata_id, (), "profile missing")
    if not _profile_is_current(profile):
        return SlotFacts(slot.name, "invalid", None, metadata_id, (), "profile not current")
    actual_id = paired_profile_id(profile / CONFIG_MANIFEST_NAME, profile / DATA_MANIFEST_NAME)
    if actual_id is None:
        return SlotFacts(slot.name, "invalid", None, metadata_id, (), "profile unpaired")
    orders = _slot_orders(profile)
    if orders is None:
        return SlotFacts(slot.name, "invalid", actual_id, metadata_id, (), "orders unreadable")
    detail = "ok" if metadata_id == actual_id else "slot metadata profile id mismatch"
    return SlotFacts(slot.name, "current", actual_id, metadata_id, orders, detail)


def _not_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)


def _profile_is_current(profile: Path) -> bool:
    try:
        _inspect_profile(profile)
    except RehearsalCutoverError:
        return False
    return True


def _slot_orders(profile: Path) -> tuple[tuple[object, ...], ...] | None:
    try:
        with closing(open_read_only_database(profile / DATABASE_FILE_NAME)) as opened:
            rows = opened.execute(_ORDERS_QUERY).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        return None
    return tuple(tuple(row) for row in rows)


def _probe_lock(root: Path) -> bool:
    lock = root / LOCK_FILE
    if not os.path.lexists(lock):
        return True
    try:
        held = hold_lock(lock, create=False)
    except (LockBusy, LockUnavailable, ImportError):
        return False
    held.release()
    return True


def _stale_temporaries(root: Path) -> tuple[str, ...]:
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return ()
    return tuple(
        entry.name
        for entry in entries
        if entry.name.startswith(f".{MARKER_FILE}.") and entry.name.endswith(".tmp")
    )


__all__ = [
    "VERDICT_NEEDS_REVIEW",
    "CrashAssessment",
    "SlotFacts",
    "assess_crashed_cutover",
]
