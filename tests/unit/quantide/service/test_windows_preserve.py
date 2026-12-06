r"""Preserve the installed old runtime before a Windows in-place upgrade.

A Windows in-place upgrade overwrites ``{app}\runtime``. To make a pending
migration recoverable, the installed old runtime must be copied to a controlled
``previous-runtime`` directory and proven to still run the old version *before*
any overwrite. These cases drive the real :func:`preserve_runtime` against a
temporary filesystem with fake runtime wrappers:

* positive: a real (fake) runtime is copied and its version proven;
* negative: a missing source, an existing target, a copy failure, a probe that
  cannot run, or a placeholder ``0.0.0`` version is a controlled refusal, and a
  partial copy is cleaned up so it can never be mistaken for a preserved runtime.

No real install/service/registry; only temporary prefixes and fake executables.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from quantide.service import windows_preserve

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="Fake python.exe wrappers in these unit tests use POSIX #!/bin/sh scripts",
)

_PROBE_WRAPPER = """#!/bin/sh
case "$1" in
  -c) printf '%s\\n' '{{"app_version": "{version}"}}'; exit 0;;
esac
exit 0
"""


def _old_runtime(tmp_path: Path, *, version: str = "0.6.0") -> Path:
    root = tmp_path / "app" / "runtime"
    root.mkdir(parents=True)
    python = root / "python.exe"
    python.write_text(_PROBE_WRAPPER.format(version=version))
    python.chmod(0o755)
    (root / "marker.txt").write_text("old-runtime\n")
    return root


def test_preserve_copies_and_proves_the_old_runtime(tmp_path: Path) -> None:
    source = _old_runtime(tmp_path)
    target = tmp_path / "previous-runtime"

    preserved = windows_preserve.preserve_runtime(source, target, probe=lambda _: "0.6.0")

    assert preserved.version == "0.6.0"
    assert preserved.python == target / "python.exe"
    assert (target / "marker.txt").read_text() == "old-runtime\n"
    assert (target / "python.exe").is_file()


def test_preserve_refuses_missing_source(tmp_path: Path) -> None:
    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(tmp_path / "absent", tmp_path / "previous-runtime")
    assert caught.value.stage == "source"
    assert not (tmp_path / "previous-runtime").exists()


def test_preserve_refuses_existing_target(tmp_path: Path) -> None:
    source = _old_runtime(tmp_path)
    target = tmp_path / "previous-runtime"
    target.mkdir()
    (target / "sentinel").write_text("keep\n")

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    assert caught.value.stage == "target"
    # The existing target is never overwritten or cleaned up.
    assert (target / "sentinel").read_text() == "keep\n"


def test_preserve_refuses_unprovable_runtime_and_cleans_up(tmp_path: Path) -> None:
    """A source runtime whose own executor cannot run is refused before copying."""
    source = tmp_path / "app" / "runtime"
    source.mkdir(parents=True)
    python = source / "python.exe"
    python.write_text("#!/bin/sh\nexit 1\n")  # always fails
    python.chmod(0o755)
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    # The source itself is unprovable: refuse before copying anything.
    assert caught.value.stage == "source-probe"
    # No partial copy is left behind.
    assert not target.exists()


def test_preserve_refuses_placeholder_version(tmp_path: Path) -> None:
    source = _old_runtime(tmp_path, version="0.0.0")
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    assert caught.value.stage == "source-probe"
    assert not target.exists()


def test_preserve_refuses_missing_executable(tmp_path: Path) -> None:
    source = tmp_path / "app" / "runtime"
    source.mkdir(parents=True)
    (source / "marker.txt").write_text("no python here\n")
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    assert caught.value.stage == "source-executable"
    assert not target.exists()


def test_preserve_uses_real_probe_for_a_real_interpreter(tmp_path: Path) -> None:
    """The default probe runs the executable and proves its own ``quantide``.

    A bare interpreter delegates to the real interpreter but carries no
    ``quantide`` of its own, so the isolated default probe refuses it rather than
    borrowing the host checkout. This pins that the default probe is provenance
    aware; the copy/publish lifecycle is exercised with an injected probe above.
    """
    source = tmp_path / "app" / "runtime"
    source.mkdir(parents=True)
    python = source / "python.exe"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    assert caught.value.stage == "source-probe"
    assert not target.exists()


# --- reviewer counterexample: the copy must report the *source* version ---


_RELATIVE_WRAPPER = """#!/bin/sh
version=0.7.0
if [ -r "$(dirname "$0")/../VERSION" ]; then version=$(cat "$(dirname "$0")/../VERSION"); fi
printf '{"app_version":"%s"}\\n' "$version"
"""


def _relative_runtime(tmp_path: Path, *, source_version: str = "0.6.0") -> Path:
    """Build an old runtime whose version depends on a file *outside* the runtime dir.

    The reviewer's counterexample: the source reports ``source_version`` from a
    sibling ``VERSION`` file, but after the copy the wrapper can no longer find
    that file and falls back to a different hardcoded version.
    """
    app = tmp_path / "old"
    runtime = app / "runtime"
    runtime.mkdir(parents=True)
    (app / "VERSION").write_text(source_version)
    python = runtime / "python.exe"
    python.write_text(_RELATIVE_WRAPPER)
    python.chmod(0o755)
    return runtime


def _relative_probe(python: Path) -> str:
    """Model the wrapper: read the sibling ``VERSION`` or fall back to ``0.7.0``."""
    sibling = python.parent.parent / "VERSION"
    if sibling.is_file():
        return sibling.read_text().strip()
    return "0.7.0"


def test_preserve_refuses_version_mismatch_between_source_and_copy(
    tmp_path: Path,
) -> None:
    """The reviewer's bypass: a copy that reports a different version is refused.

    The source runtime proves ``0.6.0`` but the copied executable reports
    ``0.7.0`` (it lost its sibling ``VERSION`` file). ``preserve_runtime`` must
    bind the proof to the *source* runtime version and refuse -- never report ok
    with the copy's divergent version.
    """
    source = _relative_runtime(tmp_path, source_version="0.6.0")
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target, probe=_relative_probe)
    # The mismatch is a controlled refusal, and the owned copy is cleaned up.
    assert caught.value.stage in {"mismatch", "probe", "published-probe"}
    assert not target.exists()


def test_preserve_binds_and_returns_the_source_version(tmp_path: Path) -> None:
    """On success the returned version is the source-proven version, not the copy's."""
    source = _old_runtime(tmp_path, version="0.6.0")
    target = tmp_path / "previous-runtime"

    preserved = windows_preserve.preserve_runtime(source, target, probe=lambda _: "0.6.0")

    assert preserved.version == "0.6.0"
    assert preserved.source_version == "0.6.0"
    assert preserved.source_python == source / "python.exe"


def test_preserve_refuses_when_the_source_executor_is_unprovable(tmp_path: Path) -> None:
    """An old runtime whose own executor cannot prove its version is refused."""
    source = tmp_path / "app" / "runtime"
    source.mkdir(parents=True)
    python = source / "python.exe"
    python.write_text("#!/bin/sh\nexit 1\n")
    python.chmod(0o755)
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    # The source itself is unprovable: refuse before copying anything.
    assert caught.value.stage == "source-probe"
    assert not target.exists()


def test_preserve_refuses_an_executor_that_leaves_the_target(
    tmp_path: Path,
) -> None:
    """A copied executor that resolves outside the target is not a real preservation."""
    source = tmp_path / "app" / "runtime"
    source.mkdir(parents=True)
    real = tmp_path / "elsewhere" / "real-python"
    real.parent.mkdir()
    real.write_text(_PROBE_WRAPPER.format(version="0.6.0"))
    real.chmod(0o755)
    python = source / "python.exe"
    python.symlink_to(real)  # a symlink out of the runtime tree
    target = tmp_path / "previous-runtime"

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target, probe=lambda _: "0.6.0")
    # The copy would run something outside the preserved tree: refuse.
    assert caught.value.stage == "executable"
    assert not target.exists()


def test_preserve_does_not_clean_up_a_target_it_did_not_create(
    tmp_path: Path,
) -> None:
    """Cleanup is scoped to the target this run created, never a pre-existing one."""
    source = _relative_runtime(tmp_path, source_version="0.6.0")
    target = tmp_path / "previous-runtime"
    target.mkdir()
    (target / "foreign").write_text("not ours\n")

    with pytest.raises(windows_preserve.PreserveRefused) as caught:
        windows_preserve.preserve_runtime(source, target)
    assert caught.value.stage == "target"
    # A target this run did not create is left untouched.
    assert (target / "foreign").read_text() == "not ours\n"
