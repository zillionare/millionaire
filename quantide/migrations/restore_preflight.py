"""Read-only restore preflight for one verified candidate profile bundle.

This module is the planning half of FR-5106's restore chain. It never creates,
writes, deletes or migrates anything. Given one candidate bundle and explicit
target roots, it re-verifies the bundle, rebuilds the candidate's trusted facts,
then returns an isolated restore plan or raises a named refusal *before* a
future writer could run:

- the bundle is re-verified by :func:`verify_profile_bundle`; a caller cannot
  pass a manifest, digest, ``verified`` flag or ``restore_ready`` assertion;
- target roots are literal absolute paths outside the source checkout, with no
  ``..`` and no user-created symlink anywhere in their ancestor chain;
  :func:`plan_restore` may target a future root whose ancestors are still
  missing, while :func:`plan_rehearsal` matches the drill and requires the
  sandbox parent to exist;
- every effective workspace root must be disjoint from config/data and from
  every other effective workspace root, except the one legitimate shared root;
- the target profile must be provably stopped; ``RUNNING``, ``INITIALIZING``,
  ``MIGRATING`` and ``UNKNOWN`` all refuse;
- an existing non-empty target is never reported as overwritable: a same-profile
  target, a different-profile target, a secret file and unknown content each
  produce a distinct controlled refusal;
- the explicit or configured default market-data home is always an exclusion
  guard; the plan never maps a write into it.

The plan records the relocated ``app_home`` and each workspace's new
``factor_dir``/``strategy_dir`` value, but keeps ``complete_backup=false`` /
``restore_ready=false`` and ``rehearsal_only=true``. It is not a production
restore/apply authorisation and never replaces an in-use profile; the only
executable restore remains
:func:`quantide.migrations.restore_drill.restore_candidate_bundle` into a fresh
sandbox. :func:`plan_rehearsal` mirrors that sandbox layout so a caller can
preflight exactly what the existing drill would create.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from quantide.config.output_paths import external_runtime_path
from quantide.config.paths import normalize_data_home
from quantide.data.schema_guard import StorageState, open_read_only_database
from quantide.migrations.activity import ActivityState, inspect_profile_activity
from quantide.migrations.backup_bundle import (
    CORE_DIRECTORY,
    LAYOUT_SAME_DIRECTORY,
    BundleError,
    BundleFile,
    BundleVersionError,
    ProfileBundleManifest,
    verify_profile_bundle,
)
from quantide.migrations.backup_inventory import (
    WORKSPACE_EXTERNAL,
    WORKSPACE_SHARED,
    _is_system_alias,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.initialize import (
    CONFIG_MANIFEST_NAME,
    DATA_MANIFEST_NAME,
    DATABASE_FILE_NAME,
)
from quantide.migrations.profile import inspect_production_profile
from quantide.migrations.profile_backup import DATABASE_RELATIVE_PATH
from quantide.migrations.restore_drill import bundle_profile_id
from quantide.migrations.restore_workspaces import (
    RestoreDrillError,
    WorkspacePlan,
    plan_workspaces,
    workspace_value,
)

RESTORE_PREFLIGHT_SCOPE = "profile_bundle_restore_preflight"
MARKET_DATA_POLICY = "untouched"
SAME_PROFILE_DIRECTORY = "profile"
CONFIG_DIRECTORY = "config"
DATA_DIRECTORY = "data"
_PROFILE_ID_KEY = "profile_id"
_SECRET_NAMES = frozenset({".session-key"})


class RestorePlanError(StorageGateError):
    """A read-only restore plan was refused at a named stage.

    ``code`` is a stable machine-readable reason for callers and tests; the
    human-readable ``detail`` never echoes target contents.
    """

    def __init__(
        self,
        state: StorageState,
        detail: str,
        *,
        stage: str,
        code: str,
    ) -> None:
        super().__init__(state, detail, stage=stage)
        self.code = code


@dataclass(frozen=True)
class RestoreWorkspace:
    """One workspace root a future restore would use, with its new setting."""

    name: str
    kind: str
    target: Path
    stored_value: str


@dataclass(frozen=True)
class RestorePlan:
    """Trusted target mapping for one isolated restore; no write has happened."""

    bundle: ProfileBundleManifest
    config_home: Path
    data_home: Path
    workspace_root: Path | None
    profile_id: str
    profile_layout: str
    app_home: str
    versions: dict[str, int]
    workspaces: tuple[RestoreWorkspace, ...]
    limitations: tuple[str, ...]
    files: tuple[BundleFile, ...]
    market_data_home: Path

    def summary(self) -> dict[str, object]:
        """Return caller-facing facts without target or source paths."""
        return {
            "scope": RESTORE_PREFLIGHT_SCOPE,
            "complete_backup": False,
            "restore_ready": False,
            "rehearsal_only": True,
            "can_replace_live_profile": False,
            "profile_layout": self.profile_layout,
            "profile_id": self.profile_id,
            "app_home_relocated": bool(self.app_home),
            "versions": dict(self.versions),
            "files": len(self.files),
            "workspaces": [{"name": item.name, "kind": item.kind} for item in self.workspaces],
            "limitations": list(self.limitations),
            "market_data": {
                "included": False,
                "policy": MARKET_DATA_POLICY,
            },
        }


def plan_restore(
    bundle_root: str | Path,
    *,
    config_home: str | Path,
    data_home: str | Path | None = None,
    workspace_root: str | Path | None = None,
    market_data_home: str | Path | None = None,
) -> RestorePlan:
    """Build one isolated restore plan without writing anything.

    The bundle is fully re-verified first. Target roots are then checked
    literally and through their ancestor chains. Existing content is never
    overwritten or reported as safe to overwrite: only absent or empty roots
    are accepted. Market data is only an exclusion guard; the plan never maps a
    write into ``market_data_home``.
    """
    bundle = _verified_bundle(bundle_root)
    return _plan(
        bundle,
        config_home=config_home,
        data_home=data_home,
        workspace_root=workspace_root,
        market_data_home=_effective_market_data_home(market_data_home),
    )


def plan_rehearsal(
    bundle_root: str | Path,
    sandbox: str | Path,
    *,
    market_data_home: str | Path | None = None,
) -> RestorePlan:
    """Plan the fixed sandbox layout used by the existing restore drill.

    The sandbox must not exist yet, matching
    :func:`restore_candidate_bundle`; its parent directory must already exist.
    A same-directory bundle maps both roots to
    ``<sandbox>/profile``; a separate bundle maps ``<sandbox>/config`` and
    ``<sandbox>/data``. External/shared workspaces are relocated to
    ``<sandbox>/<name>``, exactly as the drill creates them.
    """
    bundle = _verified_bundle(bundle_root)
    market = _effective_market_data_home(market_data_home)
    base = _explicit_root(sandbox, bundle, market)
    if os.path.lexists(base):
        raise _error("target_exists", "演练沙箱必须尚不存在", stage="destination")
    if not base.parent.is_dir():
        raise _error(
            "target_parent_missing",
            "演练沙箱的父目录必须已存在，与既有演练入口一致",
            stage="destination",
        )
    if bundle.profile_layout == LAYOUT_SAME_DIRECTORY:
        config = base / SAME_PROFILE_DIRECTORY
        data = config
    else:
        config = base / CONFIG_DIRECTORY
        data = base / DATA_DIRECTORY
    needs_workspace = any(
        item.kind in (WORKSPACE_EXTERNAL, WORKSPACE_SHARED) for item in bundle.workspaces
    )
    return _plan(
        bundle,
        config_home=config,
        data_home=data,
        workspace_root=base if needs_workspace else None,
        market_data_home=market,
    )


def _plan(
    bundle: ProfileBundleManifest,
    *,
    config_home: str | Path,
    data_home: str | Path | None,
    workspace_root: str | Path | None,
    market_data_home: Path,
) -> RestorePlan:
    settings = _bundle_settings(bundle)
    profile_id = _bundle_profile_id(bundle)
    config = _explicit_root(config_home, bundle, market_data_home)
    data = _target_data_root(bundle, config, data_home, market_data_home)
    workspace = _target_workspace_root(bundle, workspace_root, market_data_home)
    workspaces = _workspace_targets(bundle, settings, config, workspace)
    _require_disjoint_workspaces(workspaces, config, data)
    _require_no_existing_content(config, data, workspaces, profile_id)
    return RestorePlan(
        bundle=bundle,
        config_home=config,
        data_home=data,
        workspace_root=workspace,
        profile_id=profile_id,
        profile_layout=bundle.profile_layout,
        app_home=_restored_app_home(settings, data),
        versions=dict(bundle.versions),
        workspaces=workspaces,
        limitations=bundle.limitations,
        files=bundle.core_files + bundle.user_files,
        market_data_home=market_data_home,
    )


def _verified_bundle(bundle_root: str | Path) -> ProfileBundleManifest:
    try:
        return verify_profile_bundle(bundle_root)
    except BundleVersionError as error:
        raise RestorePlanError(
            StorageState.UNKNOWN,
            error.detail,
            stage="version",
            code="bundle_version",
        ) from None
    except BundleError as error:
        raise RestorePlanError(
            StorageState(error.state),
            error.detail,
            stage=error.stage,
            code="bundle_invalid",
        ) from None


def _bundle_profile_id(bundle: ProfileBundleManifest) -> str:
    try:
        return bundle_profile_id(bundle)
    except RestoreDrillError as error:
        raise RestorePlanError(
            StorageState.UNKNOWN,
            error.detail,
            stage="bundle",
            code="bundle_profile_missing",
        ) from None


def _bundle_settings(bundle: ProfileBundleManifest) -> tuple[str, str, str]:
    database = bundle.root / CORE_DIRECTORY / DATABASE_RELATIVE_PATH
    try:
        with closing(open_read_only_database(database)) as connection:
            row = connection.execute(
                "SELECT app_home, factor_dir, strategy_dir FROM app_state WHERE id = 1"
            ).fetchone()
    except (sqlite3.Error, OSError, ValueError):
        raise _error("bundle_database", "无法只读读取候选包设置", stage="bundle") from None
    if row is None:
        return "", "", ""
    return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""))


def _effective_market_data_home(value: str | Path | None) -> Path:
    """Resolve the configured market-data home so it is always an exclusion guard."""
    if value is not None:
        try:
            explicit = Path(value).expanduser()
        except (OSError, RuntimeError, ValueError):
            raise _error("market_data_invalid", "默认行情根路径非法", stage="market_data") from None
        if "\x00" in str(value) or not explicit.is_absolute():
            raise _error(
                "market_data_invalid",
                "默认行情根必须是显式绝对路径",
                stage="market_data",
            )
    try:
        return Path(normalize_data_home(value))
    except (OSError, RuntimeError, ValueError):
        raise _error(
            "market_data_invalid", "默认行情根无法解析或位于源码树", stage="market_data"
        ) from None


def _restored_app_home(settings: tuple[str, str, str], data: Path) -> str:
    """Mirror the drill: a non-empty app_home is relocated to the target data root."""
    return str(data) if settings[0].strip() else ""


def _explicit_root(
    value: str | Path,
    bundle: ProfileBundleManifest,
    market_data_home: str | Path | None,
) -> Path:
    try:
        candidate = Path(value).expanduser()
    except (RuntimeError, ValueError, OSError):
        raise _error("invalid_path", "目标根路径非法", stage="path") from None
    if "\x00" in str(value) or not candidate.is_absolute():
        raise _error("invalid_path", "目标根必须是显式绝对路径", stage="path")
    if any(part == ".." for part in candidate.parts):
        raise _error("invalid_path", "目标根不能包含 ..", stage="path")
    _require_safe_target(candidate)
    try:
        external_runtime_path(candidate)
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        raise _error("target_in_source", "目标根必须位于源码树之外", stage="destination") from None
    if _overlaps(resolved, bundle.root):
        raise _error(
            "target_overlaps_bundle",
            "目标根不能与候选包相等或互相包含",
            stage="destination",
        )
    if _overlaps_market_data(resolved, market_data_home):
        raise _error(
            "target_overlaps_market_data",
            "目标根不能与默认行情根相等或互相包含",
            stage="market_data",
        )
    return candidate


def _target_data_root(
    bundle: ProfileBundleManifest,
    config: Path,
    value: str | Path | None,
    market_data_home: str | Path | None,
) -> Path:
    if bundle.profile_layout == LAYOUT_SAME_DIRECTORY:
        if value is None:
            return config
        data = _explicit_root(value, bundle, market_data_home)
        if not _same_path(data, config):
            raise _error(
                "layout_mismatch",
                "同目录候选包要求 config/data 指向同一显式根",
                stage="layout",
            )
        return config
    if value is None:
        raise _error("layout_mismatch", "分离候选包需要显式的 data 根", stage="layout")
    data = _explicit_root(value, bundle, market_data_home)
    if _overlaps(config.resolve(), data.resolve()):
        raise _error(
            "root_overlap",
            "config 与 data 根不能相等或互相包含",
            stage="layout",
        )
    return data


def _same_path(value: str | Path, config: Path) -> bool:
    try:
        return Path(value).expanduser().resolve() == config.resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def _target_workspace_root(
    bundle: ProfileBundleManifest,
    value: str | Path | None,
    market_data_home: str | Path | None,
) -> Path | None:
    needs = any(item.kind in (WORKSPACE_EXTERNAL, WORKSPACE_SHARED) for item in bundle.workspaces)
    if value is None:
        if needs:
            raise _error(
                "workspace_root_required",
                "候选包含外部/共享工作区，需要显式的重定位根",
                stage="layout",
            )
        return None
    if not needs:
        raise _error(
            "workspace_root_unused",
            "候选没有外部/共享工作区，拒绝忽略给定的重定位根",
            stage="layout",
        )
    return _explicit_root(value, bundle, market_data_home)


def _workspace_targets(
    bundle: ProfileBundleManifest,
    settings: tuple[str, str, str],
    config: Path,
    workspace: Path | None,
) -> tuple[RestoreWorkspace, ...]:
    root = workspace if workspace is not None else config
    try:
        plans = plan_workspaces(bundle, settings, config, root)
    except RestoreDrillError as error:
        raise RestorePlanError(
            StorageState.UNKNOWN,
            error.detail,
            stage=error.stage,
            code="layout_invalid",
        ) from None
    results: list[RestoreWorkspace] = []
    for plan in plans:
        target = _effective_target(plan)
        _require_safe_target(target)
        results.append(
            RestoreWorkspace(
                name=plan.name,
                kind=plan.kind,
                target=target,
                stored_value=workspace_value(plan),
            )
        )
    return tuple(results)


def _effective_target(plan: WorkspacePlan) -> Path:
    if plan.effective is None:
        raise _error("layout_invalid", "工作区有效目录缺失", stage="layout")
    return plan.effective


def _require_disjoint_workspaces(
    workspaces: tuple[RestoreWorkspace, ...],
    config: Path,
    data: Path,
) -> None:
    external = [item for item in workspaces if item.kind in (WORKSPACE_EXTERNAL, WORKSPACE_SHARED)]
    for item in external:
        target = item.target.resolve()
        if _overlaps(target, config.resolve()) or _overlaps(target, data.resolve()):
            raise _error(
                "root_overlap",
                "外部工作区目标不能与 config/data 重叠",
                stage="layout",
            )
    seen: dict[Path, str] = {}
    for item in external:
        resolved = item.target.resolve()
        previous = seen.get(resolved)
        if previous is not None and WORKSPACE_SHARED not in (previous, item.kind):
            raise _error(
                "root_overlap",
                "两个外部工作区不能指向同一目录",
                stage="layout",
            )
        seen[resolved] = item.kind


def _require_safe_target(candidate: Path) -> None:
    problem = _target_chain_problem(candidate)
    if problem == "symlink":
        raise _error(
            "target_unsafe",
            "目标根或任一上级路径是符号链接",
            stage="destination",
        )
    if problem is not None:
        raise _error(
            "target_not_directory",
            "目标根或其上级路径不是可创建目录",
            stage="destination",
        )


def _target_chain_problem(path: Path) -> str | None:
    """Inspect each literal component; a missing chain is safe to create."""
    parts = path.parts
    start = 1 if path.anchor else 0
    current = Path(path.anchor) if path.anchor else Path()
    for part in parts[start:]:
        current = current / part
        problem = _component_problem(current)
        if problem is not None:
            return problem
    return None


def _component_problem(current: Path) -> str | None:
    try:
        mode = os.lstat(current).st_mode
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return "not_directory"
    except (OSError, ValueError):
        return "unsafe"
    if stat.S_ISLNK(mode):
        return None if _is_system_alias(current) else "symlink"
    return None if stat.S_ISDIR(mode) else "not_directory"


def _require_no_existing_content(
    config: Path,
    data: Path,
    workspaces: tuple[RestoreWorkspace, ...],
    profile_id: str,
) -> None:
    roots = [config]
    if not _overlaps(config.resolve(), data.resolve()):
        roots.append(data)
    for item in workspaces:
        if item.kind not in (WORKSPACE_EXTERNAL, WORKSPACE_SHARED):
            continue
        if not any(_overlaps(item.target.resolve(), root.resolve()) for root in roots):
            roots.append(item.target)
    non_empty = [root for root in roots if _names(root)]
    if not non_empty:
        return
    _require_stopped(config, data)
    if any(_contains_symlink(root) for root in non_empty):
        raise _error(
            "target_unknown_content",
            "目标目录含链接，不能报告为可覆盖",
            stage="target",
        )
    _refuse_existing(non_empty, config, data, profile_id)


def _names(root: Path) -> tuple[str, ...]:
    if not os.path.lexists(root):
        return ()
    try:
        with os.scandir(root) as iterator:
            return tuple(entry.name for entry in iterator)
    except OSError:
        raise _error("target_unreadable", "目标根无法读取，拒绝继续", stage="target") from None


def _require_stopped(config: Path, data: Path) -> None:
    activity = inspect_profile_activity(config, data)
    if activity.state is ActivityState.STOPPED:
        return
    if activity.state in (
        ActivityState.RUNNING,
        ActivityState.INITIALIZING,
        ActivityState.MIGRATING,
    ):
        raise RestorePlanError(
            StorageState.LOCKED,
            "目标 profile 仍被活动进程占用，拒绝恢复",
            stage="activity",
            code="target_active",
        )
    raise RestorePlanError(
        StorageState.UNKNOWN,
        "无法判定目标 profile 是否已停止，拒绝恢复",
        stage="activity",
        code="target_activity_unknown",
    )


def _refuse_existing(
    roots: list[Path],
    config: Path,
    data: Path,
    expected: str,
) -> None:
    existing = _existing_profile_id(config, data)
    if existing is not None:
        if existing == expected:
            raise _error(
                "target_profile_same",
                "目标已有同一 profile，候选包只能演练，不能覆盖",
                stage="target",
            )
        raise _error(
            "target_profile_different",
            "目标已有另一个 profile，拒绝覆盖",
            stage="target",
        )
    if any(_contains_secret(root) for root in roots):
        raise _error(
            "target_secret_present",
            "目标目录含凭据文件，不能报告为可覆盖",
            stage="target",
        )
    raise _error(
        "target_unknown_content",
        "目标目录含未知内容，不能报告为可覆盖",
        stage="target",
    )


def _contains_secret(root: Path) -> bool:
    return any(name in _SECRET_NAMES for name in _names(root))


def _contains_symlink(root: Path) -> bool:
    try:
        with os.scandir(root) as iterator:
            return any(entry.is_symlink() for entry in iterator)
    except OSError:
        raise _error("target_unreadable", "目标根无法读取，拒绝继续", stage="target") from None


def _existing_profile_id(config: Path, data: Path) -> str | None:
    config_manifest = config / CONFIG_MANIFEST_NAME
    data_manifest = data / DATA_MANIFEST_NAME
    config_id = _manifest_profile_id(config_manifest)
    data_id = _manifest_profile_id(data_manifest)
    if config_id is None or data_id is None or config_id != data_id:
        return None
    try:
        inspection = inspect_production_profile(
            config / DATABASE_FILE_NAME,
            config_manifest_path=config_manifest,
            data_manifest_path=data_manifest,
            config_dir=config,
            data_home=data,
        )
    except (OSError, ValueError):
        return None
    if inspection.state is not StorageState.CURRENT:
        return None
    return config_id


def _manifest_profile_id(path: Path) -> str | None:
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get(_PROFILE_ID_KEY)
    return value if isinstance(value, str) and value else None


def _overlaps_market_data(candidate: Path, market_data_home: str | Path | None) -> bool:
    if market_data_home is None:
        return False
    try:
        market = Path(market_data_home).expanduser()
    except (RuntimeError, ValueError, OSError):
        raise _error("market_data_invalid", "默认行情根路径非法", stage="market_data") from None
    if "\x00" in str(market_data_home) or not market.is_absolute():
        raise _error(
            "market_data_invalid",
            "默认行情根必须是显式绝对路径",
            stage="market_data",
        )
    try:
        resolved = market.resolve()
    except (OSError, RuntimeError, ValueError):
        raise _error("market_data_invalid", "默认行情根无法解析", stage="market_data") from None
    return _overlaps(candidate, resolved)


def _overlaps(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _error(code: str, detail: str, *, stage: str) -> RestorePlanError:
    return RestorePlanError(StorageState.UNKNOWN, detail, stage=stage, code=code)


__all__ = [
    "MARKET_DATA_POLICY",
    "RESTORE_PREFLIGHT_SCOPE",
    "RestorePlan",
    "RestorePlanError",
    "RestoreWorkspace",
    "plan_rehearsal",
    "plan_restore",
]
