"""Offline ``millionaire restore``: rebuild one verified candidate into a new root.

This is the first user-facing restore entry. It is deliberately narrower than a
production rollback:

* the source is one already-published candidate bundle, re-verified read-only
  from its bytes; the caller cannot pass a manifest, a digest or a
  ``restore_ready`` flag;
* the destination is one explicit, brand-new, empty root outside the source
  checkout and outside the default market-data home; an existing directory,
  an existing profile, a link, unknown content or an active profile is refused
  before the first write;
* the rebuild reuses the existing strict drill, so the bundle's declared
  profile-root layout (single ``profile/`` root or separate ``config/`` and
  ``data/`` roots), controlled workspace facts and shared-workspace evidence are
  enforced by the same rules the drill already proved;
* it never touches the original profile, never overwrites an existing one and
  never treats the candidate as a complete backup.

The candidate flags stay ``complete_backup=false`` / ``restore_ready=false``:
default market data, session secrets and the host-local Skill export registry
are still out of scope. A successful restore only proves that this candidate can
be reconstructed into a fresh directory, not that it can roll back a live
profile.

Exit codes follow the shared upgrade contract:

* ``0`` the candidate was restored and re-checked as ``CURRENT``;
* ``2`` invalid request, unsafe/existing/overlapping target, or no usable
  profile in the target;
* ``4`` the candidate is corrupt, incompatible or outside the supported scope;
* ``5`` lock, disk or write failure.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from quantide.data.schema_guard import StorageState
from quantide.migrations.errors import StorageGateError
from quantide.migrations.restore_drill import (
    RestoredProfile,
    RestoreDrillError,
    restore_candidate_bundle,
)
from quantide.migrations.restore_preflight import (
    RestorePlan,
    RestorePlanError,
    plan_rehearsal,
)
from quantide.service.cli_envelope import envelope
from quantide.service.upgrade_cli import (
    EXIT_CURRENT,
    EXIT_INCOMPATIBLE,
    EXIT_LOCKED,
    EXIT_REQUEST,
)

RESTORE_CLI_SCOPE = "profile_bundle_restore"

_REQUEST_CODES = frozenset(
    {
        "invalid_path",
        "layout_mismatch",
        "market_data_invalid",
        "root_overlap",
        "target_exists",
        "target_in_source",
        "target_not_directory",
        "target_overlaps_bundle",
        "target_overlaps_market_data",
        "target_parent_missing",
        "target_profile_different",
        "target_profile_same",
        "target_secret_present",
        "target_unknown_content",
        "target_unreadable",
        "target_unsafe",
        "workspace_root_required",
        "workspace_root_unused",
    }
)
_ACTIVITY_CODES = frozenset({"target_active", "target_activity_unknown"})
_WRITE_STAGES = frozenset({"copy"})
_REQUEST_STAGES = frozenset({"destination", "path"})


def _payload(
    command: str,
    *,
    ok: bool,
    status: str,
    exit_code: int,
    data: dict[str, Any] | None = None,
    code: str | None = None,
    message: str | None = None,
) -> tuple[dict[str, Any], int]:
    diagnostics = [{"code": code or status, "message": message}] if message is not None else []
    return (
        envelope(
            command,
            ok=ok,
            status=status,
            exit_code=exit_code,
            data=data,
            diagnostics=diagnostics,
        ),
        exit_code,
    )


def _request(
    command: str, message: str, code: str = "INVALID_REQUEST"
) -> tuple[dict[str, Any], int]:
    return _payload(
        command,
        ok=False,
        status="ERROR",
        exit_code=EXIT_REQUEST,
        code=code,
        message=message,
    )


def _incompatible(
    command: str, message: str, code: str = "BUNDLE_INVALID"
) -> tuple[dict[str, Any], int]:
    return _payload(
        command,
        ok=False,
        status="INCOMPATIBLE",
        exit_code=EXIT_INCOMPATIBLE,
        code=code,
        message=message,
    )


def _write_failure(
    command: str, message: str, code: str = "RESTORE_FAILED"
) -> tuple[dict[str, Any], int]:
    return _payload(
        command,
        ok=False,
        status="ERROR",
        exit_code=EXIT_LOCKED,
        code=code,
        message=message,
    )


def _locked(command: str, message: str) -> tuple[dict[str, Any], int]:
    return _payload(
        command,
        ok=False,
        status="LOCKED",
        exit_code=EXIT_LOCKED,
        code="LOCKED",
        message=message,
    )


def _argument(args: Any, name: str, *, code: str, guidance: str) -> Path:
    value = getattr(args, name, None)
    if not value:
        raise _MissingArgument(code, guidance)
    return Path(value)


class _MissingArgument(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _plan_failure(command: str, error: RestorePlanError) -> tuple[dict[str, Any], int]:
    if error.state is StorageState.LOCKED or error.code in _ACTIVITY_CODES:
        return _locked(command, error.detail)
    if error.state is StorageState.MISSING:
        return _request(command, error.detail, "BUNDLE_NOT_FOUND")
    if error.code in _REQUEST_CODES:
        return _request(command, error.detail, error.code)
    return _incompatible(command, error.detail, error.code)


def _drill_failure(command: str, error: StorageGateError) -> tuple[dict[str, Any], int]:
    if error.state is StorageState.LOCKED:
        return _locked(command, error.detail)
    if error.stage in _WRITE_STAGES:
        return _write_failure(command, error.detail, "RESTORE_WRITE_FAILED")
    if error.stage in _REQUEST_STAGES:
        return _request(command, error.detail, "DESTINATION_REFUSED")
    return _incompatible(command, error.detail, "RESTORE_REFUSED")


def _bundle_exclusions(plan: RestorePlan) -> list[dict[str, str]]:
    return [
        {
            "role": item.role,
            "path": item.path,
            "reason": item.reason,
            "category": item.category,
        }
        for item in plan.bundle.exclusions
    ]


def _restored_data(
    plan: RestorePlan,
    restored: RestoredProfile,
    *,
    bundle: Path,
    target: Path,
) -> dict[str, Any]:
    return {
        "scope": RESTORE_CLI_SCOPE,
        "bundle": str(bundle),
        "target": str(target),
        "profile_layout": plan.profile_layout,
        "config_home": str(restored.config_home),
        "data_home": str(restored.data_home),
        "profile_id": restored.profile_id,
        "files": len(restored.files),
        "workspaces": [{"name": item.name, "kind": item.kind} for item in plan.workspaces],
        "excluded": _bundle_exclusions(plan),
        "limitations": list(restored.limitations),
        "complete_backup": False,
        "restore_ready": False,
        "verified": True,
        "restored": True,
        "replaced_existing_profile": False,
        "market_data": {"included": False, "policy": "untouched"},
    }


def restore_bundle(args: Any) -> tuple[dict[str, Any], int]:
    """Restore one verified candidate bundle into a brand-new empty root."""
    command = "restore"
    try:
        bundle = _argument(
            args,
            "bundle",
            code="MISSING_BUNDLE",
            guidance=(
                "缺少 --bundle：必须显式指定由 `millionaire backup --output` 创建的候选包根。"
            ),
        )
        target = _argument(
            args,
            "target",
            code="MISSING_TARGET",
            guidance=(
                "缺少 --target：必须显式指定一个仓外、父目录已存在且尚不存在的"
                "全新空目录。命令不会覆盖既有 profile，也不会选择默认位置。"
                "示例：millionaire restore --bundle PATH "
                '--target "$HOME/millionaire-restore-YYYYMMDD"。'
            ),
        )
    except _MissingArgument as error:
        return _request(command, str(error), error.code)

    try:
        plan = plan_rehearsal(bundle, target)
    except RestorePlanError as error:
        return _plan_failure(command, error)
    except (OSError, ValueError):
        return _incompatible(command, "无法读取候选包，拒绝恢复")

    try:
        restored = restore_candidate_bundle(bundle, target)
    except RestoreDrillError as error:
        return _drill_failure(command, error)
    except (StorageGateError, OSError, ValueError):
        return _write_failure(command, "恢复写入失败，未完成")

    data = _restored_data(plan, restored, bundle=bundle, target=target)
    return _payload(
        command,
        ok=True,
        status="RESTORED",
        exit_code=EXIT_CURRENT,
        data=data,
    )


def _render_exclusions(excluded: list[dict[str, Any]]) -> list[str]:
    if not excluded:
        return []
    return [
        "未纳入项:",
        *(f"- {item.get('path')}: {item.get('reason')}" for item in excluded),
    ]


def render_text(payload: dict[str, Any]) -> str:
    if not payload.get("ok"):
        diagnostics = payload.get("diagnostics") or [{}]
        first = diagnostics[0]
        message = first.get("message") or payload.get("status")
        return f"{payload.get('status')}: {message}"
    data = payload.get("data") or {}
    lines = [
        "Millionaire restore",
        "结果: 已恢复到全新空目录（不是覆盖或回滚既有 profile）",
        f"状态: {payload.get('status')}",
        f"包: {data.get('bundle')}",
        f"目标: {data.get('target')}",
        f"profile 根布局: {data.get('profile_layout')}",
        f"config home: {data.get('config_home')}",
        f"data home: {data.get('data_home')}",
        (
            f"complete_backup: {data.get('complete_backup')}  "
            f"restore_ready: {data.get('restore_ready')}"
        ),
        f"文件: {data.get('files')} 个",
        "恢复后校验: CURRENT（profile_id 配对一致）",
    ]
    lines.extend(_render_exclusions(data.get("excluded") or []))
    limitations = data.get("limitations") or []
    if limitations:
        lines.append("限制:")
        lines.extend(f"- {item}" for item in limitations)
    lines.append(
        "下一步: 将 QUANTIDE_CONFIG_HOME 指向上面的 config home"
        "（分离布局还需把 QUANTIDE_DATA_HOME 指向 data home）后再启动服务；"
        "同一目录布局可直接用该 profile 根。"
    )
    lines.append(
        "提示: 该候选包不含行情、会话密钥或 Skill 目标登记；"
        "不能用它覆盖既有 profile，也不能替代完整备份。"
    )
    return "\n".join(lines)


__all__ = ["RESTORE_CLI_SCOPE", "render_text", "restore_bundle"]
