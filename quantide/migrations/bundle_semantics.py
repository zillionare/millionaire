"""Controlled role/path bindings shared by the candidate bundle manifest.

This module reuses the read-only inventory's own role/path contract
(:data:`quantide.migrations.backup_inventory.CONFIG_FACT_FILES`,
``CONFIG_FACT_DIRS`` and ``WORKSPACES``) so the offline verifier can bind every
declared ``user_files`` path to the roles that layout can actually produce.

It is layout knowledge only: it says which role a given backup-relative path may
carry, not which files the original host held, and it does not authenticate an
unsigned bundle against a malicious whole-package rewrite.
"""

from __future__ import annotations

from collections.abc import Iterable

from quantide.migrations.backup_inventory import (
    CATEGORY_DUPLICATE,
    CATEGORY_EXCLUDED,
    CONFIG_EXCLUSIONS,
    CONFIG_FACT_DIRS,
    CONFIG_FACT_FILES,
    CONFIG_REGISTRATIONS,
    REASON_DUPLICATE,
    REASON_MARKET_DATA,
    WORKSPACE_EXTERNAL,
    WORKSPACE_KINDS,
    WORKSPACE_SHARED,
    WORKSPACES,
    WorkspaceLayout,
)
from quantide.migrations.portable_paths import conflict_problem, path_problem
from quantide.migrations.user_staging import LIMITATION_SHARED_WORKSPACE


def _is_beneath(parts: tuple[str, ...], base: str) -> bool:
    """Return whether ``parts`` is a file strictly under the ``base`` directory."""
    base_parts = tuple(base.split("/"))
    return len(parts) > len(base_parts) and parts[: len(base_parts)] == base_parts


def allowed_user_roles(relative_path: str) -> frozenset[str]:
    """Return the roles the inventory layout permits for one user-relative path.

    ``relative_path`` is the backup-relative path with the bundle's
    ``user_files/`` prefix already removed (for example ``config/models/x.bin``
    or ``user-files/factors/y.py``). An empty result means the path is not part
    of the controlled non-core layout and must be refused.
    """
    parts = tuple(relative_path.split("/"))
    roles: set[str] = set()
    for role, path in CONFIG_FACT_FILES.values():
        if relative_path == path:
            roles.add(role)
    for role, path in CONFIG_FACT_DIRS.values():
        if _is_beneath(parts, path):
            roles.add(role)
    for _field, _name, role, local, external in WORKSPACES:
        # A workspace directory may be staged as the base role (default/only
        # copy or external root) or as the reserved local copy (``*_local``)
        # when an external root owns the base role.
        if _is_beneath(parts, local):
            roles.update((role, f"{role}_local"))
        if _is_beneath(parts, external):
            roles.add(role)
    return frozenset(roles)


MARKET_DATA_EXCLUSION = (
    "market_data",
    "data",
    REASON_MARKET_DATA,
    CATEGORY_EXCLUDED,
)


def _allowed_exclusions() -> frozenset[tuple[str, str, str, str]]:
    """Return the closed set of role/path/reason/category combinations the plan can emit."""
    allowed = {MARKET_DATA_EXCLUSION}
    for name, (role, reason) in CONFIG_EXCLUSIONS.items():
        allowed.add((role, f"config/{name}", reason, CATEGORY_EXCLUDED))
    for name, (role, reason) in CONFIG_REGISTRATIONS.items():
        allowed.add((role, f"config/{name}", reason, CATEGORY_EXCLUDED))
    # ``WORKSPACES`` is walked in order and each root is claimed once. The first
    # workspace always claims its external root before any later one, so only a
    # later workspace can find that root already seen and become a duplicate.
    for _field, _name, role, _local, external in WORKSPACES[1:]:
        allowed.add((role, external, REASON_DUPLICATE, CATEGORY_DUPLICATE))
    return frozenset(allowed)


ALLOWED_EXCLUSIONS = _allowed_exclusions()


def _is_under_any(relative: str, roots: frozenset[str]) -> bool:
    parts = relative.split("/")
    return any("/".join(parts[:index]) in roots for index in range(1, len(parts) + 1))


def exclusion_problem(
    exclusions: Iterable[tuple[str, str, str, str]],
    included_files: Iterable[tuple[str, str]],
    limitations: Iterable[str],
) -> str | None:
    """Return a stable problem code for the exclusion list, or ``None`` if valid.

    ``included_files`` holds each declared user file as ``(relative_path,
    role)``. The check is offline and structural: it uses only the closed
    inventory contract, the declared included files and the declared
    limitations. It never consults the original profile or an absolute source
    path.
    """
    included = tuple(included_files)
    seen: set[tuple[str, str]] = set()
    excluded_roots: set[str] = set()
    duplicate_roles: set[str] = set()
    market = 0
    duplicate = 0
    for role, path, reason, category in exclusions:
        if (role, path) in seen:
            return "exclusion_duplicate"
        seen.add((role, path))
        if (role, path, reason, category) not in ALLOWED_EXCLUSIONS:
            return "exclusion_unknown"
        excluded_roots.add(path)
        if category == CATEGORY_DUPLICATE:
            duplicate += 1
            duplicate_roles.add(role)
        if (role, path, reason, category) == MARKET_DATA_EXCLUSION:
            market += 1
    if market != 1:
        return "market_data_count"
    if duplicate > 1:
        return "exclusion_duplicate"
    roots = frozenset(excluded_roots)
    if any(_is_under_any(relative, roots) for relative, _role in included):
        return "exclusion_conflict"
    if any(role in duplicate_roles for _relative, role in included):
        return "exclusion_conflict"
    shared = LIMITATION_SHARED_WORKSPACE in set(limitations)
    if (duplicate > 0) != shared:
        return "shared_limitation"
    return None


def user_path_problem(relatives: Iterable[str]) -> str | None:
    """Return a portable-path or alias problem for declared user files, or ``None``."""
    values = list(relatives)
    for relative in values:
        problem = path_problem(relative)
        if problem is not None:
            return problem
    return conflict_problem(values)


def workspace_names() -> tuple[str, ...]:
    """Return the workspace order the inventory plan always emits."""
    return tuple(name for _field, name, _role, _local, _external in WORKSPACES)


def parse_workspace_layout(value: object) -> tuple[WorkspaceLayout, ...]:
    """Parse the controlled per-workspace layout facts, in fixed order.

    Raises :class:`ValueError` on any malformed entry so the caller can map it
    to its own manifest error. Only ``name``/``kind`` facts are accepted; they
    carry no source path and no stored absolute value.
    """
    names = workspace_names()
    if not isinstance(value, list) or len(value) != len(names):
        raise ValueError("workspace_layout_count")
    entries: list[WorkspaceLayout] = []
    for entry, expected in zip(value, names, strict=True):
        if not isinstance(entry, dict) or set(entry) != {"name", "kind"}:
            raise ValueError("workspace_layout_fields")
        name, kind = entry["name"], entry["kind"]
        if name != expected:
            raise ValueError("workspace_layout_order")
        if not isinstance(kind, str) or kind not in WORKSPACE_KINDS:
            raise ValueError("workspace_layout_kind")
        entries.append(WorkspaceLayout(name, kind))
    return tuple(entries)


def workspace_evidence_problem(
    workspaces: Iterable[WorkspaceLayout],
    exclusions: Iterable[tuple[str, str, str, str]],
    limitations: Iterable[str],
) -> str | None:
    """Return a stable code tying layout facts to shared exclusion evidence.

    ``strategies`` is the only workspace a duplicate role can claim, so its
    ``shared`` fact and the shared limitation must agree exactly, and a
    non-shared bundle must not carry any duplicate exclusion. ``factors`` can
    never be the shared duplicate.
    """
    facts = {item.name: item.kind for item in workspaces}
    shared_fact = facts.get("strategies") == WORKSPACE_SHARED
    if facts.get("factors") == WORKSPACE_SHARED:
        return "workspace_shared_factor"
    duplicates = [entry for entry in exclusions if entry[3] == CATEGORY_DUPLICATE]
    if shared_fact != (LIMITATION_SHARED_WORKSPACE in set(limitations)):
        return "workspace_shared_limitation"
    if shared_fact:
        if len(duplicates) != 1:
            return "workspace_shared_duplicate"
        if facts.get("factors") != WORKSPACE_EXTERNAL:
            return "workspace_shared_owner"
        return None
    if duplicates:
        return "workspace_duplicate_without_shared"
    return None


__all__ = [
    "ALLOWED_EXCLUSIONS",
    "MARKET_DATA_EXCLUSION",
    "allowed_user_roles",
    "exclusion_problem",
    "parse_workspace_layout",
    "user_path_problem",
    "workspace_evidence_problem",
    "workspace_names",
]
