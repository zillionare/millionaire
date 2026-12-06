"""A preserved runtime is only claimed once the *final* path is proven to run it.

The reviewer's bypass (``ac5117-preserve-published``): the source and the private
staging copy both report ``0.6.0``, but after the rename to the final
``previous-runtime`` the executor there reports ``0.7.0``. A success receipt must
bind the version measured at the final restore path, and a final-path mismatch
must be an explicit refusal that never reaches old-service install/start.

Publication must also be exclusive: an empty target directory that appears during
the proof is another owner's data and must not be replaced by ``os.rename`` on
POSIX. These cases use a fake executor and a temporary prefix only -- no real
install, service or registry.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from quantide.service import windows_preserve as preserve

_MARKER = "old-runtime\n"


def _origin(tmp_path: Path) -> Path:
    origin = tmp_path / "old"
    origin.mkdir()
    (origin / "python.exe").write_bytes(b"fixture")
    (origin / "marker.txt").write_text(_MARKER)
    return origin


def _final_path_probe(origin: Path, target: Path):
    """Report 0.6.0 everywhere except the *final* path, which reports 0.7.0."""

    def probe(executable: Path) -> str:
        if executable.parent == target:
            return "0.7.0"
        return "0.6.0"

    return probe


def test_success_is_bound_to_the_final_path_version(tmp_path: Path) -> None:
    """A final path that reports a different version is refused, not reported ok."""
    origin = _origin(tmp_path)
    target = tmp_path / "previous-runtime"

    with pytest.raises(preserve.PreserveRefused) as caught:
        preserve.preserve_runtime(origin, target, probe=_final_path_probe(origin, target))

    # The final-path mismatch is a controlled refusal, never success/0.6.0.
    assert caught.value.stage in {"published-probe", "mismatch"}
    # The half-published target is released (it was created by this run).
    assert not target.exists()


def test_success_receipt_records_the_final_path_version(tmp_path: Path) -> None:
    """A passing final path binds the measured version into the receipt."""
    origin = _origin(tmp_path)
    target = tmp_path / "previous-runtime"

    preserved = preserve.preserve_runtime(origin, target, probe=lambda _exe: "0.6.0")

    assert preserved.version == "0.6.0"
    assert preserved.published_version == "0.6.0"
    assert preserved.python == target / "python.exe"
    assert (target / "marker.txt").read_text() == _MARKER


def test_publish_never_replaces_an_intervening_empty_target(tmp_path: Path) -> None:
    """An empty target that appears during the proof is kept, never clobbered."""
    origin = _origin(tmp_path)
    target = tmp_path / "previous-runtime"

    def probe(executable: Path) -> str:
        if executable.parent != origin and executable.parent != target:
            # Staging probe: create the intervening empty target, then pass.
            if not target.exists():
                target.mkdir()
        return "0.6.0"

    with pytest.raises(preserve.PreserveRefused):
        preserve.preserve_runtime(origin, target, probe=probe)

    # The intervening directory is left exactly as it was: still empty, not
    # replaced by the staged payload (which contains python.exe / marker.txt).
    assert target.is_dir()
    assert list(target.iterdir()) == []


def test_publish_never_replaces_an_intervening_populated_target(tmp_path: Path) -> None:
    """A populated target that appears during the proof is kept untouched."""
    origin = _origin(tmp_path)
    target = tmp_path / "previous-runtime"

    def probe(executable: Path) -> str:
        if executable.parent != origin and executable.parent != target:
            if not target.exists():
                target.mkdir()
                (target / "other-owner.txt").write_bytes(b"keep me")
        return "0.6.0"

    with pytest.raises(preserve.PreserveRefused):
        preserve.preserve_runtime(origin, target, probe=probe)

    assert (target / "other-owner.txt").read_bytes() == b"keep me"


def test_a_replaced_payload_shell_is_not_recursively_deleted(tmp_path: Path) -> None:
    """If the private payload shell is swapped during the proof, its data is kept.

    Cleanup and publish are identity-bound: the payload directory this run created
    has a different ``st_dev``/``st_ino`` after being swapped, so it is never
    moved or recursively deleted even though it lives under our staging root.
    """
    origin = _origin(tmp_path)
    target = tmp_path / "previous-runtime"
    swapped: list[Path] = []

    def probe(executable: Path) -> str:
        payload = executable.parent
        if payload.name == "payload" and not swapped:
            payload.rename(payload.parent / "payload-original")
            payload.mkdir()
            (payload / "foreign.txt").write_bytes(b"keep me")
            swapped.append(payload)
        return "0.6.0"

    with pytest.raises(preserve.PreserveRefused) as caught:
        preserve.preserve_runtime(origin, target, probe=probe)

    assert caught.value.stage == "publish"
    # The foreign replacement shell is never deleted, and no target is published.
    assert (swapped[0] / "foreign.txt").read_bytes() == b"keep me"
    assert not target.exists()
