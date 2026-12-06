"""Cross-process crash assessment for the rehearsal selection cutover.

Two real, isolated subprocesses drive the same on-disk marker publish primitive
and die at two different seams: after the temporary file is staged (before the
replace) and after the atomic replace (before the directory fsync). A third,
fresh process then only *observes* the root. Every assertion is read-only: a
readable marker is not durable proof and a process-local credential can never
be rebuilt from disk.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from quantide.migrations import rehearsal_marker_io
from quantide.migrations.rehearsal_crash_assessment import (
    VERDICT_NEEDS_REVIEW,
    assess_crashed_cutover,
)
from quantide.migrations.rehearsal_cutover import select_rehearsal_slot
from quantide.migrations.rehearsal_stage import (
    STAGE_FILE,
    StageRecord,
    read_stage_record,
    write_stage_record,
)
from tests.unit.quantide.data.test_rehearsal_cutover import (
    ORDERS,
    _rehearsal,
    _same_directory_bundle,
    _tree,
)

BEFORE_REPLACE_CHILD = """
import os, sys
from pathlib import Path

from quantide.migrations import rehearsal_cutover as cutover
from quantide.migrations.rehearsal_stage import StageRecord, write_stage_record

parent = Path(sys.argv[1])
alpha_bundle = Path(sys.argv[2])
beta_bundle = Path(sys.argv[3])

rehearsal = cutover.create_rehearsal_root(parent)
cutover.restore_rehearsal_slot(rehearsal, "alpha", alpha_bundle)
cutover.restore_rehearsal_slot(rehearsal, "beta", beta_bundle)
cutover.select_rehearsal_slot(rehearsal, "alpha")
print(rehearsal.root, flush=True)

original = cutover._publish_marker


def crash_before_replace(rehearsal, slot, *, before_replace=None):
    def crash():
        write_stage_record(
            rehearsal.root,
            StageRecord("before_replace", slot.name, slot.profile_id),
        )
        os._exit(9)

    return original(rehearsal, slot, before_replace=crash)


cutover._publish_marker = crash_before_replace
cutover.select_rehearsal_slot(rehearsal, "beta")
os._exit(12)
"""


AFTER_REPLACE_CHILD = """
import os, sys
from pathlib import Path

from quantide.migrations import rehearsal_cutover as cutover

parent = Path(sys.argv[1])
alpha_bundle = Path(sys.argv[2])
beta_bundle = Path(sys.argv[3])

rehearsal = cutover.create_rehearsal_root(parent)
cutover.restore_rehearsal_slot(rehearsal, "alpha", alpha_bundle)
cutover.restore_rehearsal_slot(rehearsal, "beta", beta_bundle)
cutover.select_rehearsal_slot(rehearsal, "alpha")
print(rehearsal.root, flush=True)

# Die after os.replace but before the marker directory's fsync. No stage record
# is written here: its own directory fsync would flush the marker entry too.
cutover._fsync_directory = lambda directory: os._exit(9)
cutover.select_rehearsal_slot(rehearsal, "beta")
os._exit(12)
"""


LOCK_HOLDER = """
import sys, time
from pathlib import Path

from quantide.core.kernel_lock import hold_lock

hold_lock(Path(sys.argv[1]) / ".cutover.lock", create=True)
print("locked", flush=True)
time.sleep(60)
"""


REBUILD_CHILD = """
import json, os, sys
from pathlib import Path

from quantide.migrations.rehearsal_cutover import (
    RehearsalCutoverError,
    RehearsalRoot,
    select_rehearsal_slot,
)

root = Path(sys.argv[1])
owner = json.loads((root / ".cutover-owner.json").read_text(encoding="utf-8"))
info = root.lstat()
ancestors = []
for parent in reversed(root.resolve().parents):
    item = parent.lstat()
    ancestors.append((str(parent), item.st_dev, item.st_ino))
handle = RehearsalRoot(
    root=root,
    token=owner["token"],
    canonical=root.resolve(),
    identity=(info.st_dev, info.st_ino),
    ancestors=tuple(ancestors),
)
try:
    select_rehearsal_slot(handle, "beta")
except RehearsalCutoverError as error:
    print(error.code, flush=True)
    os._exit(0)
print("unexpected-success", flush=True)
os._exit(3)
"""


def _run_crash_child(tmp_path: Path, script: str, *args: str) -> tuple[int, Path]:
    path = tmp_path / "crash-child.py"
    path.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(path), *args],
        cwd=str(Path(__file__).resolve().parents[4]),
        capture_output=True,
        text=True,
        check=False,
    )
    root = Path(completed.stdout.strip()) if completed.stdout.strip() else Path("/nonexistent")
    return completed.returncode, root


def _bundles(tmp_path: Path) -> tuple[Path, Path]:
    alpha = _same_directory_bundle(tmp_path, "alpha", ORDERS["alpha"])
    beta = _same_directory_bundle(tmp_path, "beta", ORDERS["beta"])
    return alpha, beta


def _marker_payload(root: Path) -> dict:
    return json.loads((root / "selection.json").read_text(encoding="utf-8"))


def _profile_id(root: Path, slot: str) -> str:
    payload = json.loads((root / slot / ".slot.json").read_text(encoding="utf-8"))
    return payload["profile_id"]


def test_process_dying_before_replace_leaves_old_marker_and_needs_review(tmp_path):
    parent = (tmp_path / "crash-before").resolve()
    parent.mkdir()
    alpha, beta = _bundles(tmp_path)

    code, root = _run_crash_child(
        tmp_path, BEFORE_REPLACE_CHILD, str(parent), str(alpha), str(beta)
    )

    assert code == 9
    assert root.parent == parent
    assert _marker_payload(root)["slot"] == "alpha"
    temporaries = [
        item.name
        for item in root.iterdir()
        if item.name.startswith(".selection.json.") and item.name.endswith(".tmp")
    ]
    assert len(temporaries) == 1
    stage = read_stage_record(root)
    assert stage == StageRecord("before_replace", "beta", _profile_id(root, "beta"))

    scene = _tree(root)
    assessment = assess_crashed_cutover(root)
    assert _tree(root) == scene

    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.marker_state == "valid"
    assert assessment.observed_slot == "alpha"
    assert assessment.lock_reacquirable is True
    assert assessment.stage == stage
    assert assessment.stale_temporaries == tuple(temporaries)
    assert "readable_is_not_durable" in assessment.reasons
    assert "process_local_credentials_unavailable" in assessment.reasons
    assert "stage_record_is_diagnostic_only" in assessment.reasons
    assert "stage_record_differs_from_observed_facts" in assessment.reasons
    assert "stale_temporaries_present" in assessment.reasons

    facts = {slot.name: slot for slot in assessment.slots}
    assert facts["alpha"].state == "current"
    assert facts["alpha"].orders == (ORDERS["alpha"],)
    assert facts["beta"].state == "current"
    assert facts["beta"].orders == (ORDERS["beta"],)


def test_process_dying_after_replace_before_directory_fsync_is_not_durable(tmp_path):
    parent = (tmp_path / "crash-after").resolve()
    parent.mkdir()
    alpha, beta = _bundles(tmp_path)

    code, root = _run_crash_child(
        tmp_path, AFTER_REPLACE_CHILD, str(parent), str(alpha), str(beta)
    )

    assert code == 9
    # A normal process exit keeps the replaced, readable marker visible. That is
    # exactly what the assessment must refuse to promote to durable proof.
    assert _marker_payload(root)["slot"] == "beta"
    assert not [
        item
        for item in root.iterdir()
        if item.name.startswith(".selection.json.") and item.name.endswith(".tmp")
    ]
    assert read_stage_record(root) is None

    scene = _tree(root)
    assessment = assess_crashed_cutover(root)
    assert _tree(root) == scene

    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.marker_state == "valid"
    assert assessment.observed_slot == "beta"
    assert assessment.lock_reacquirable is True
    assert assessment.stage is None
    assert assessment.stale_temporaries == ()
    assert "readable_is_not_durable" in assessment.reasons
    assert "stage_record_absent" in assessment.reasons

    facts = {slot.name: slot for slot in assessment.slots}
    assert facts["alpha"].state == "current"
    assert facts["alpha"].orders == (ORDERS["alpha"],)
    assert facts["beta"].state == "current"
    assert facts["beta"].orders == (ORDERS["beta"],)


def test_readable_marker_without_stage_is_still_needs_review(tmp_path):
    rehearsal, _alpha, _beta, _alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()

    assessment = assess_crashed_cutover(rehearsal.root)

    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.marker_state == "valid"
    assert assessment.observed_slot == "alpha"
    assert assessment.stage is None
    assert "stage_record_absent" in assessment.reasons
    assert assessment.to_dict()["authorizes_switch"] is False


def test_absent_marker_is_reported_without_creating_anything(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(rehearsal.root)

    assert _tree(rehearsal.root) == scene
    assert not (rehearsal.root / ".cutover.lock").exists()
    assert assessment.marker_state == "absent"
    assert assessment.observed_slot is None
    assert "marker_absent" in assessment.reasons
    assert assessment.lock_reacquirable is True
    assert assessment.authorizes_switch is False


def test_marker_to_missing_slot_is_needs_review_and_left_untouched(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["slot"] = "gamma"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(rehearsal.root)

    assert _tree(rehearsal.root) == scene
    assert assessment.marker_state == "valid"
    assert assessment.observed_slot == "gamma"
    assert "marker_slot_absent" in assessment.reasons
    assert assessment.authorizes_switch is False


def test_stage_record_matching_observed_facts_stays_diagnostic(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    write_stage_record(
        rehearsal.root,
        StageRecord("before_replace", "alpha", alpha_slot.profile_id),
    )

    assessment = assess_crashed_cutover(rehearsal.root)

    assert "stage_record_is_diagnostic_only" in assessment.reasons
    assert "stage_record_differs_from_observed_facts" not in assessment.reasons
    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False


def test_stage_record_never_overrides_the_observed_marker(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    write_stage_record(
        rehearsal.root,
        StageRecord("after_replace", "beta", beta_slot.profile_id),
    )

    assessment = assess_crashed_cutover(rehearsal.root)

    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.observed_slot == "alpha"
    assert assessment.stage == StageRecord(
        "after_replace", "beta", beta_slot.profile_id
    )
    assert "stage_record_is_diagnostic_only" in assessment.reasons
    assert "stage_record_differs_from_observed_facts" in assessment.reasons
    # A diagnostic record never rewrites or moves the marker or the slots.
    assert (rehearsal.root / "selection.json").is_file()
    assert alpha_slot.profile_id != beta_slot.profile_id


def test_copied_tree_and_stage_record_are_observation_only(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    write_stage_record(
        rehearsal.root,
        StageRecord("after_replace", "alpha", _profile_id(rehearsal.root, "alpha")),
    )
    copied = (tmp_path / "copied-root").resolve()
    shutil.copytree(rehearsal.root, copied)

    assessment = assess_crashed_cutover(copied)

    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.marker_state == "valid"
    assert assessment.observed_slot == "alpha"
    assert assessment.stage is not None
    assert (copied / "selection.json").read_bytes() == (
        rehearsal.root / "selection.json"
    ).read_bytes()
    # Identical copied bytes are still not a credential and never a recovery.
    assert assessment.to_dict()["authorizes_switch"] is False


def test_foreign_marker_and_slot_link_are_reported_but_never_cleaned(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"do-not-touch")
    marker.unlink()
    os.symlink(outside, marker)
    linked_slot = rehearsal.root / "gamma"
    linked_slot.symlink_to(alpha_slot.config_home.parent, target_is_directory=True)

    assessment = assess_crashed_cutover(rehearsal.root)

    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.marker_state == "foreign"
    assert assessment.observed_slot is None
    assert "marker_foreign" in assessment.reasons
    assert marker.is_symlink()
    assert os.readlink(marker).removeprefix("\\\\?\\") == str(outside)
    assert outside.read_bytes() == b"do-not-touch"
    assert linked_slot.is_symlink()
    assert [slot.name for slot in assessment.slots] == ["alpha", "beta"]


def test_held_lock_is_not_reported_as_reacquirable_and_is_never_unlinked(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    script = tmp_path / "lock-holder.py"
    script.write_text(LOCK_HOLDER, encoding="utf-8")
    child = subprocess.Popen(
        [sys.executable, str(script), str(rehearsal.root)],
        cwd=str(Path(__file__).resolve().parents[4]),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "locked"
        assessment = assess_crashed_cutover(rehearsal.root)
        assert assessment.verdict == VERDICT_NEEDS_REVIEW
        assert assessment.lock_reacquirable is False
        assert "lock_not_reacquirable" in assessment.reasons
        assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    finally:
        child.kill()
        child.wait()

    assert (rehearsal.root / ".cutover.lock").is_file()
    assert assess_crashed_cutover(rehearsal.root).lock_reacquirable is True
    assert (rehearsal.root / ".cutover.lock").is_file()


def test_fresh_process_cannot_rebuild_the_root_credential_from_disk(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker_before = (rehearsal.root / "selection.json").read_bytes()
    script = tmp_path / "rebuild-child.py"
    script.write_text(REBUILD_CHILD, encoding="utf-8")

    completed = subprocess.run(
        [sys.executable, str(script), str(rehearsal.root)],
        cwd=str(Path(__file__).resolve().parents[4]),
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "root_replaced"
    assert (rehearsal.root / "selection.json").read_bytes() == marker_before
    assert assess_crashed_cutover(rehearsal.root).authorizes_switch is False


def test_symlinked_root_is_not_read_through_the_link(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    link = tmp_path / "root-link"
    link.symlink_to(rehearsal.root, target_is_directory=True)
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(link)

    assert _tree(rehearsal.root) == scene
    assert link.is_symlink()
    assert assessment.verdict == VERDICT_NEEDS_REVIEW
    assert assessment.authorizes_switch is False
    assert assessment.marker_state == "unread"
    assert assessment.observed_slot is None
    assert assessment.slots == ()
    assert assessment.lock_reacquirable is False
    assert assessment.stage is None
    assert "root_is_symlink" in assessment.reasons
    assert "assessment_never_reads_through_links" in assessment.reasons


def test_symlinked_ancestor_is_not_read_through_the_link(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    alias = tmp_path / "alias"
    alias.symlink_to(rehearsal.root.parent, target_is_directory=True)
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(alias / rehearsal.root.name)

    assert _tree(rehearsal.root) == scene
    assert alias.is_symlink()
    assert assessment.marker_state == "unread"
    assert assessment.observed_slot is None
    assert assessment.slots == ()
    assert assessment.lock_reacquirable is False
    assert "root_ancestor_symlink" in assessment.reasons


def test_link_rejection_never_calls_a_reader(tmp_path, monkeypatch):
    from quantide.migrations import rehearsal_crash_assessment as module

    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    link = tmp_path / "root-link"
    link.symlink_to(rehearsal.root, target_is_directory=True)

    def fail(*_args, **_kwargs):
        raise AssertionError("a reader was called on an untrusted path")

    for name in (
        "_read_marker",
        "_read_slots",
        "_probe_lock",
        "read_stage_record",
        "_stale_temporaries",
    ):
        monkeypatch.setattr(module, name, fail)

    assessment = module.assess_crashed_cutover(link)

    assert assessment.marker_state == "unread"
    assert assessment.slots == ()
    assert assessment.authorizes_switch is False


def test_missing_and_non_directory_roots_are_unread(tmp_path):
    missing = tmp_path / "does-not-exist"
    assessment = assess_crashed_cutover(missing)
    assert assessment.marker_state == "unread"
    assert "root_missing" in assessment.reasons

    plain_file = tmp_path / "plain-file"
    plain_file.write_bytes(b"x")
    assessment = assess_crashed_cutover(plain_file)
    assert assessment.marker_state == "unread"
    assert "root_not_directory" in assessment.reasons
    assert plain_file.read_bytes() == b"x"


def test_trusted_platform_alias_ancestor_is_still_observed(tmp_path, monkeypatch):
    from quantide.migrations import rehearsal_cutover

    rehearsal, _alpha, _beta, _alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    alias = tmp_path / "tmp-alias"
    alias.symlink_to(rehearsal.root.parent, target_is_directory=True)
    # /tmp and /var are trusted platform aliases on POSIX; mark this test alias
    # as one to prove the same seam still observes a real root.
    monkeypatch.setattr(
        rehearsal_cutover,
        "_is_platform_alias",
        lambda path: str(path) == str(alias),
    )

    assessment = assess_crashed_cutover(alias / rehearsal.root.name)

    assert assessment.marker_state == "valid"
    assert assessment.observed_slot == "alpha"
    facts = {slot.name: slot for slot in assessment.slots}
    assert facts["alpha"].state == "current"
    assert facts["alpha"].orders == (ORDERS["alpha"],)
    assert assessment.authorizes_switch is False


def test_marker_and_slot_metadata_cannot_hide_a_real_profile_id_mismatch(tmp_path):
    rehearsal, _alpha, _beta, alpha_slot, _beta_slot = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    fake = "f" * 32
    marker = rehearsal.root / "selection.json"
    marker_payload = json.loads(marker.read_text(encoding="utf-8"))
    marker_payload["profile_id"] = fake
    marker.write_text(json.dumps(marker_payload), encoding="utf-8")
    slot_metadata = rehearsal.root / "alpha" / ".slot.json"
    slot_payload = json.loads(slot_metadata.read_text(encoding="utf-8"))
    slot_payload["profile_id"] = fake
    slot_metadata.write_text(json.dumps(slot_payload), encoding="utf-8")
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(rehearsal.root)

    assert _tree(rehearsal.root) == scene
    facts = {slot.name: slot for slot in assessment.slots}
    assert facts["alpha"].state == "current"
    assert facts["alpha"].profile_id == alpha_slot.profile_id
    assert facts["alpha"].profile_id != fake
    assert facts["alpha"].metadata_profile_id == fake
    assert facts["alpha"].detail == "slot metadata profile id mismatch"
    assert facts["alpha"].orders == (ORDERS["alpha"],)
    assert "slot_metadata_profile_mismatch:alpha" in assessment.reasons
    assert "marker_profile_mismatch" in assessment.reasons
    assert assessment.observed_profile_id == fake
    assert assessment.authorizes_switch is False
    # The real manifests are never rewritten and the spoofed copies stay intact.
    assert json.loads(
        (alpha_slot.config_home / "config_manifest.json").read_text(encoding="utf-8")
    )["profile_id"] == alpha_slot.profile_id


def test_slot_metadata_missing_owner_is_invalid_not_trusted(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    metadata = rehearsal.root / "alpha" / ".slot.json"
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    payload["owner"] = ""
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(rehearsal.root)

    assert _tree(rehearsal.root) == scene
    facts = {slot.name: slot for slot in assessment.slots}
    assert facts["alpha"].state == "invalid"
    assert facts["alpha"].orders == ()
    assert "marker_slot_invalid" in assessment.reasons
    assert assessment.authorizes_switch is False


def test_marker_missing_owner_is_foreign_not_trusted(tmp_path):
    rehearsal, *_rest = _rehearsal(tmp_path)
    select_rehearsal_slot(rehearsal, "alpha")
    marker = rehearsal.root / "selection.json"
    payload = json.loads(marker.read_text(encoding="utf-8"))
    payload["owner"] = ""
    marker.write_text(json.dumps(payload), encoding="utf-8")
    scene = _tree(rehearsal.root)

    assessment = assess_crashed_cutover(rehearsal.root)

    assert _tree(rehearsal.root) == scene
    assert assessment.marker_state == "foreign"
    assert assessment.observed_slot is None
    assert "marker_foreign" in assessment.reasons


def test_stage_record_round_trip_and_contract_rejections(tmp_path):
    root = tmp_path / "stage-root"
    root.mkdir()
    record = StageRecord("before_replace", "alpha", "profile-1")

    assert read_stage_record(root) is None
    write_stage_record(root, record)
    assert read_stage_record(root) == record

    path = root / STAGE_FILE
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["extra"] = True
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert read_stage_record(root) is None

    path.write_bytes(b"x" * 5000)
    assert read_stage_record(root) is None

    write_stage_record(tmp_path, record, token="outside")
    path.unlink()
    path.symlink_to(tmp_path / STAGE_FILE)
    assert read_stage_record(root) is None


@pytest.mark.parametrize(
    "record",
    [
        StageRecord("during_replace", "alpha", "profile-1"),
        StageRecord("before_replace", "Alpha", "profile-1"),
        StageRecord("before_replace", "alpha", ""),
    ],
)
def test_stage_record_rejects_invalid_input(tmp_path, record):
    root = tmp_path / "stage-root"
    root.mkdir()

    with pytest.raises(ValueError):
        write_stage_record(root, record)
    assert not (root / STAGE_FILE).exists()


def test_stage_write_failure_leaves_no_partial_or_temporary_record(tmp_path, monkeypatch):
    root = tmp_path / "stage-root"
    root.mkdir()

    def fail_write(descriptor, data):
        raise OSError("injected stage write failure")

    monkeypatch.setattr(rehearsal_marker_io, "write_all", fail_write)
    with pytest.raises(OSError):
        write_stage_record(root, StageRecord("before_replace", "alpha", "profile-1"))

    assert list(root.iterdir()) == []


def test_stage_publish_without_directory_fsync_is_still_only_diagnostic(
    tmp_path, monkeypatch
):
    root = tmp_path / "stage-root"
    root.mkdir()
    write_stage_record(root, StageRecord("before_replace", "alpha", "profile-1"))

    def fail_directory_fsync(directory):
        raise OSError("injected directory fsync failure")

    monkeypatch.setattr(rehearsal_marker_io, "fsync_directory", fail_directory_fsync)
    with pytest.raises(rehearsal_marker_io.PublishUnconfirmed):
        write_stage_record(root, StageRecord("after_replace", "beta", "profile-2"))

    # The replacement is readable but was never directory-fsynced, so it remains
    # diagnostic evidence only.
    assert read_stage_record(root) == StageRecord(
        "after_replace", "beta", "profile-2"
    )
    assert [item.name for item in root.iterdir() if item.name.endswith(".tmp")] == []
