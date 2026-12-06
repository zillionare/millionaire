"""A failed copy must not publish partial files or discard another owner's data."""

from pathlib import Path
from unittest.mock import patch

import pytest

from quantide.service import windows_preserve as preserve


def test_interrupted_copy_never_leaves_a_published_runtime(tmp_path: Path) -> None:
    origin = tmp_path / "old"
    origin.mkdir()
    (origin / "python.exe").write_bytes(b"fixture")
    target = tmp_path / "previous-runtime"

    def interrupt(_source, destination, **_kwargs):
        partial = Path(destination)
        partial.mkdir(exist_ok=True)
        (partial / "incomplete").write_bytes(b"partial")
        raise OSError("interrupted copy")

    with patch.object(preserve.shutil, "copytree", side_effect=interrupt), pytest.raises(
        preserve.PreserveRefused
    ):
        preserve.preserve_runtime(origin, target, probe=lambda _: "0.6.0")
    assert not target.exists()


def test_version_refusal_preserves_an_intervening_directory(tmp_path: Path) -> None:
    origin = tmp_path / "old"
    origin.mkdir()
    (origin / "python.exe").write_bytes(b"fixture")
    target = tmp_path / "previous-runtime"

    def probe(executable: Path) -> str:
        if executable.parent == origin:
            return "0.6.0"
        if target.exists():
            target.rename(tmp_path / "moved-aside")
        target.mkdir()
        (target / "other-owner.txt").write_bytes(b"keep me")
        return "0.7.0"

    with pytest.raises(preserve.PreserveRefused):
        preserve.preserve_runtime(origin, target, probe=probe)
    assert (target / "other-owner.txt").read_bytes() == b"keep me"
