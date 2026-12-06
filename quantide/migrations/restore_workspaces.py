"""Offline workspace decisions for the internal restore rehearsal.

The candidate bundle records one controlled ``kind`` per workspace, derived by
the writer from the checked source plan. This module cross-checks that fact
against the verified SQLite settings and the declared role/file layout using the
same pure rules as bundle verification, then maps each decision to a sandbox
root. It is layout knowledge only: facts carry no source path, and stored
absolute strings are never resolved or compared as platform aliases.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from quantide.data.schema_guard import StorageState
from quantide.migrations.backup_bundle import BundleFile, ProfileBundleManifest
from quantide.migrations.backup_inventory import (
    WORKSPACE_EXTERNAL,
    WORKSPACE_IMPLICIT,
    WORKSPACE_KINDS,
    WORKSPACE_LOCAL,
    WORKSPACE_SHARED,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.user_staging import LIMITATION_SHARED_WORKSPACE
from quantide.migrations.workspace_rules import (
    CONFIG_DIRECTORY,
    EXTERNAL_FACTORS,
    EXTERNAL_STRATEGIES,
    FACTOR_DIRECTORY,
    LOCAL_FACTORS,
    LOCAL_STRATEGIES,
    STRATEGY_DIRECTORY,
    USER_DIRECTORY,
    build_workspace_roles,
    workspace_semantics_problem,
)

_WORKSPACES = (
    (FACTOR_DIRECTORY, "user_factors", LOCAL_FACTORS, EXTERNAL_FACTORS),
    (STRATEGY_DIRECTORY, "user_strategies", LOCAL_STRATEGIES, EXTERNAL_STRATEGIES),
)


class RestoreDrillError(StorageGateError):
    """A restore rehearsal was refused or failed at a named stage."""


@dataclass(frozen=True)
class WorkspacePlan:
    """One trusted workspace decision derived from roles/paths and stored value."""

    name: str
    role: str
    local_prefix: str
    external_prefix: str
    kind: str  # WORKSPACE_IMPLICIT | WORKSPACE_LOCAL | WORKSPACE_EXTERNAL | WORKSPACE_SHARED
    effective: Path | None
    active_local: tuple[BundleFile, ...]
    active_external: tuple[BundleFile, ...]
    retained_local: tuple[BundleFile, ...]


def plan_workspaces(
    bundle: ProfileBundleManifest,
    settings: tuple[str, str, str],
    config_home: Path,
    root: Path,
) -> tuple[WorkspacePlan, ...]:
    """Decide each workspace's effective location from the verified layout facts."""
    factor_kind, strategy_kind = _declared_kinds(bundle)
    factor_raw, strategy_raw = settings[1], settings[2]
    kinds = {FACTOR_DIRECTORY: factor_kind, STRATEGY_DIRECTORY: strategy_kind}
    problem = workspace_semantics_problem(
        build_workspace_roles([(item.path, item.role) for item in bundle.user_files], kinds),
        factor_raw,
        strategy_raw,
        shared_limitation=LIMITATION_SHARED_WORKSPACE in bundle.limitations,
    )
    if problem is not None:
        raise RestoreDrillError(
            StorageState.UNKNOWN,
            "候选包工作区布局事实与设置或文件角色矛盾",
            stage="layout",
        )
    if strategy_kind == WORKSPACE_SHARED:
        return _plan_shared_workspaces(bundle, root)
    return _plan_separate_workspaces(
        bundle.user_files,
        (factor_kind, strategy_kind),
        config_home,
        root,
    )


def _declared_kinds(bundle: ProfileBundleManifest) -> tuple[str, str]:
    declared = {item.name: item.kind for item in bundle.workspaces}
    if set(declared) != {FACTOR_DIRECTORY, STRATEGY_DIRECTORY} or any(
        kind not in WORKSPACE_KINDS for kind in declared.values()
    ):
        raise RestoreDrillError(StorageState.UNKNOWN, "候选包工作区布局事实不完整", stage="layout")
    return declared[FACTOR_DIRECTORY], declared[STRATEGY_DIRECTORY]


def _plan_separate_workspaces(
    user_files: tuple[BundleFile, ...],
    kinds: tuple[str, str],
    config_home: Path,
    root: Path,
) -> tuple[WorkspacePlan, ...]:
    plans: list[WorkspacePlan] = []
    for workspace, kind in zip(_WORKSPACES, kinds, strict=True):
        local_files, external_files = _workspace_files(user_files, *workspace)
        active_local = tuple(item for item in local_files if item.role == workspace[1])
        retained_local = tuple(item for item in local_files if item.role != workspace[1])
        effective = (
            config_home / workspace[0]
            if kind in (WORKSPACE_IMPLICIT, WORKSPACE_LOCAL)
            else root / workspace[0]
        )
        plans.append(
            WorkspacePlan(
                *workspace,
                kind,
                effective,
                active_local,
                external_files,
                retained_local,
            )
        )
    return tuple(plans)


def _plan_shared_workspaces(
    bundle: ProfileBundleManifest,
    root: Path,
) -> tuple[WorkspacePlan, ...]:
    """Rebuild one factor-owned shared root and keep both local retained copies.

    The shared semantics were already proven by the pure rules. The two stored
    strings are never resolved or compared as paths; this method only maps the
    decided shared root into the sandbox.
    """
    factor_local, factor_external = _workspace_files(
        bundle.user_files, "factors", "user_factors", LOCAL_FACTORS, EXTERNAL_FACTORS
    )
    strategy_local, _strategy_external = _workspace_files(
        bundle.user_files,
        "strategies",
        "user_strategies",
        LOCAL_STRATEGIES,
        EXTERNAL_STRATEGIES,
    )
    shared_root = root / FACTOR_DIRECTORY
    factor_retained = tuple(item for item in factor_local if item.role == "user_factors_local")
    strategy_retained = tuple(
        item for item in strategy_local if item.role == "user_strategies_local"
    )
    return (
        WorkspacePlan(
            "factors",
            "user_factors",
            LOCAL_FACTORS,
            EXTERNAL_FACTORS,
            WORKSPACE_EXTERNAL,
            shared_root,
            (),
            factor_external,
            factor_retained,
        ),
        WorkspacePlan(
            "strategies",
            "user_strategies",
            LOCAL_STRATEGIES,
            EXTERNAL_STRATEGIES,
            WORKSPACE_SHARED,
            shared_root,
            (),
            (),
            strategy_retained,
        ),
    )


def _workspace_files(
    user_files: tuple[BundleFile, ...],
    name: str,
    role: str,
    local_prefix: str,
    external_prefix: str,
) -> tuple[tuple[BundleFile, ...], tuple[BundleFile, ...]]:
    """Split and role-check the local and external files of one workspace."""
    local = tuple(item for item in user_files if item.path.startswith(local_prefix))
    external = tuple(item for item in user_files if item.path.startswith(external_prefix))
    if any(item.role not in (role, f"{role}_local") for item in local):
        raise RestoreDrillError(StorageState.UNKNOWN, "本地工作区出现未知角色", stage="layout")
    if any(item.role != role for item in external):
        raise RestoreDrillError(StorageState.UNKNOWN, "外部工作区出现非活跃角色", stage="layout")
    return local, external


def workspace_value(plan: WorkspacePlan) -> str:
    return "" if plan.kind == WORKSPACE_IMPLICIT else str(plan.effective)


__all__ = [
    "CONFIG_DIRECTORY",
    "FACTOR_DIRECTORY",
    "RestoreDrillError",
    "STRATEGY_DIRECTORY",
    "USER_DIRECTORY",
    "WorkspacePlan",
    "plan_workspaces",
    "workspace_value",
]
