"""Portable backup-relative path rules shared by the writer and verifier.

The staging writer already refuses names that a case-insensitive or Windows
target could interpret differently: empty/``.``/``..`` segments, absolute or
drive-shaped paths, backslashes, ``<>:"|?*``, control characters, device names
(including superscript/wrapped forms), trailing dots or spaces, and
case-fold/directory-prefix/file-directory aliases. The offline bundle verifier
must apply the *same* rules before it reads any declared file content, otherwise
a manifest could name something the writer would never emit and the result would
depend on whether the current host filesystem happens to allow that name.

This module is pure and OS-independent; it never claims a native Windows run.
"""

from __future__ import annotations

import ntpath
from collections.abc import Iterable

_PROBLEM_INVALID = "invalid"
_PROBLEM_ABSOLUTE = "absolute"
_PROBLEM_COMPONENT = "component"
_PROBLEM_AMBIGUOUS = "ambiguous"


def _looks_like_drive(value: str) -> bool:
    return len(value) >= 2 and value[0].isalpha() and value[1] == ":"


def component_problem(part: str) -> str | None:
    """Return a stable problem code for one path segment, or ``None``."""
    if not part or part in {".", ".."}:
        return _PROBLEM_COMPONENT
    # ``ntpath.isreserved`` covers trailing dots/spaces, control characters,
    # the ``<>:"|?*`` set and device names (including COM¹/LPT² superscripts
    # and extension-wrapped forms like ``COM1.model``). A literal ``:`` is
    # rejected explicitly too so drive-letter shapes never slip through.
    if ":" in part or ntpath.isreserved(part):
        return _PROBLEM_AMBIGUOUS
    return None


def path_problem(value: str) -> str | None:
    """Return why a backup-relative path is not portable, or ``None`` if safe."""
    if not value or "\x00" in value or "\\" in value:
        return _PROBLEM_INVALID
    if value.startswith("/") or _looks_like_drive(value):
        return _PROBLEM_ABSOLUTE
    for part in value.split("/"):
        problem = component_problem(part)
        if problem is not None:
            return problem
    return None


def conflict_problem(relative_paths: Iterable[str]) -> str | None:
    """Return a case/alias conflict code across declared files, or ``None``.

    ``case`` means two declared files differ only by case; ``alias`` means a
    directory prefix collides by case or equals another declared file, i.e. a
    directory/file alias. Paths are expected to already pass
    :func:`path_problem`.
    """
    file_keys: set[str] = set()
    directory_names: dict[str, set[str]] = {}
    for value in relative_paths:
        parts = tuple(value.split("/"))
        key = "/".join(parts).casefold()
        if key in file_keys:
            return "case"
        file_keys.add(key)
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            directory_names.setdefault(prefix.casefold(), set()).add(prefix)
    for key, names in directory_names.items():
        if len(names) > 1 or key in file_keys:
            return "alias"
    return None


__all__ = ["component_problem", "conflict_problem", "path_problem"]
