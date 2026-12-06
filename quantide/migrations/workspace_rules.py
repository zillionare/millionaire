"""Pure offline workspace semantics shared by bundle verification and restore.

The candidate bundle records one controlled ``kind`` per workspace plus relative
role/path facts. This module decides, from those facts and the verified SQLite
``factor_dir``/``strategy_dir`` values alone, whether the declaration is
internally consistent. It never resolves stored strings, reads the old host or
writes anything; callers map a stable problem code to their own refusal error.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from quantide.migrations.backup_inventory import (
    WORKSPACE_EXTERNAL,
    WORKSPACE_IMPLICIT,
    WORKSPACE_LOCAL,
    WORKSPACE_SHARED,
)

FACTOR_DIRECTORY = "factors"
STRATEGY_DIRECTORY = "strategies"
CONFIG_DIRECTORY = "config"
USER_DIRECTORY = "user_files"
EXTERNAL_FACTORS = f"{USER_DIRECTORY}/user-files/{FACTOR_DIRECTORY}/"
EXTERNAL_STRATEGIES = f"{USER_DIRECTORY}/user-files/{STRATEGY_DIRECTORY}/"
CONFIG_PREFIX = f"{USER_DIRECTORY}/{CONFIG_DIRECTORY}/"
LOCAL_FACTORS = f"{CONFIG_PREFIX}{FACTOR_DIRECTORY}/"
LOCAL_STRATEGIES = f"{CONFIG_PREFIX}{STRATEGY_DIRECTORY}/"
WORKSPACE_PATHS = (
    (FACTOR_DIRECTORY, "user_factors", LOCAL_FACTORS, EXTERNAL_FACTORS),
    (STRATEGY_DIRECTORY, "user_strategies", LOCAL_STRATEGIES, EXTERNAL_STRATEGIES),
)


@dataclass(frozen=True)
class WorkspaceRoles:
    """Declared kind plus role counts for one workspace, with no source path."""

    name: str
    kind: str
    active_local: int = 0
    retained_local: int = 0
    external_files: int = 0


def build_workspace_roles(
    user_files: Iterable[tuple[str, str]], kinds: Mapping[str, str]
) -> tuple[WorkspaceRoles, ...]:
    """Count base-role, retained-copy and external files per declared workspace."""
    counts = {name: [0, 0, 0] for name, _role, _local, _external in WORKSPACE_PATHS}
    for path, role in user_files:
        for name, base_role, local_prefix, external_prefix in WORKSPACE_PATHS:
            if path.startswith(local_prefix):
                if role == base_role:
                    counts[name][0] += 1
                elif role == f"{base_role}_local":
                    counts[name][1] += 1
            elif path.startswith(external_prefix) and role == base_role:
                counts[name][2] += 1
    return tuple(
        WorkspaceRoles(name, kinds[name], *counts[name])
        for name, _role, _local, _external in WORKSPACE_PATHS
    )


def workspace_semantics_problem(
    workspaces: Iterable[WorkspaceRoles],
    factor_raw: str,
    strategy_raw: str,
    *,
    shared_limitation: bool,
) -> str | None:
    """Return a stable code for a contradictory layout/setting combination.

    The rule set is symmetric with restore: an ``implicit`` workspace needs an
    empty setting and no external/retained files; a ``local`` workspace needs a
    non-empty setting and no external/retained files (an empty explicit root is
    allowed); an ``external`` workspace needs a non-empty setting, no base-role
    local files, and may keep a retained copy (an empty external root is
    allowed). ``shared`` is only valid for strategy, needs the shared
    limitation, an external factor owner, two non-empty byte-equal settings, no
    active local files and no strategy external files. Two equal non-empty
    settings without the shared declaration are refused.
    """
    by_name = {item.name: item for item in workspaces}
    factor = by_name.get(FACTOR_DIRECTORY)
    strategy = by_name.get(STRATEGY_DIRECTORY)
    if factor is None or strategy is None:
        return "workspace_missing"
    configured = {
        FACTOR_DIRECTORY: bool(factor_raw.strip()),
        STRATEGY_DIRECTORY: bool(strategy_raw.strip()),
    }
    shared_declared = strategy.kind == WORKSPACE_SHARED
    if shared_declared != shared_limitation:
        return "workspace_shared_limitation"
    if factor.kind == WORKSPACE_SHARED:
        return "workspace_shared_factor"
    if (
        configured[FACTOR_DIRECTORY]
        and configured[STRATEGY_DIRECTORY]
        and factor_raw == strategy_raw
        and not shared_declared
    ):
        return "workspace_equal_without_shared"
    if shared_declared:
        return _shared_problem(factor, strategy, factor_raw, strategy_raw, configured)
    for item in (factor, strategy):
        problem = _kind_problem(item, configured[item.name])
        if problem is not None:
            return problem
    return None


def _shared_problem(
    factor: WorkspaceRoles,
    strategy: WorkspaceRoles,
    factor_raw: str,
    strategy_raw: str,
    configured: Mapping[str, bool],
) -> str | None:
    if factor.kind != WORKSPACE_EXTERNAL:
        return "workspace_shared_owner"
    if (
        not configured[FACTOR_DIRECTORY]
        or not configured[STRATEGY_DIRECTORY]
        or factor_raw != strategy_raw
    ):
        return "workspace_shared_settings"
    if factor.active_local or strategy.active_local:
        return "workspace_shared_active_local"
    if strategy.external_files:
        return "workspace_shared_strategy_external"
    return None


def _kind_problem(workspace: WorkspaceRoles, configured: bool) -> str | None:
    if workspace.kind == WORKSPACE_IMPLICIT:
        return _implicit_problem(workspace, configured)
    if workspace.kind == WORKSPACE_LOCAL:
        return _local_problem(workspace, configured)
    if workspace.kind == WORKSPACE_EXTERNAL:
        return _external_problem(workspace, configured)
    return "workspace_kind"


def _implicit_problem(workspace: WorkspaceRoles, configured: bool) -> str | None:
    if configured:
        return "workspace_implicit_setting"
    if workspace.external_files:
        return "workspace_implicit_external"
    if workspace.retained_local:
        return "workspace_implicit_retained"
    return None


def _local_problem(workspace: WorkspaceRoles, configured: bool) -> str | None:
    if not configured:
        return "workspace_local_setting"
    if workspace.external_files:
        return "workspace_local_external"
    if workspace.retained_local:
        return "workspace_local_retained"
    return None


def _external_problem(workspace: WorkspaceRoles, configured: bool) -> str | None:
    if not configured:
        return "workspace_external_setting"
    if workspace.active_local:
        return "workspace_external_active_local"
    return None


__all__ = [
    "CONFIG_DIRECTORY",
    "CONFIG_PREFIX",
    "EXTERNAL_FACTORS",
    "EXTERNAL_STRATEGIES",
    "FACTOR_DIRECTORY",
    "LOCAL_FACTORS",
    "LOCAL_STRATEGIES",
    "STRATEGY_DIRECTORY",
    "USER_DIRECTORY",
    "WORKSPACE_PATHS",
    "WorkspaceRoles",
    "build_workspace_roles",
    "workspace_semantics_problem",
]
