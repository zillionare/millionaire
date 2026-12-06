"""First user-facing ``millionaire backup`` slice: candidate bundle + verify.

This wires the already-verified backup primitives into one real command. It does
**not** claim a complete or restore-ready backup:

- ``millionaire backup --output PATH`` creates one candidate profile bundle for
  the explicit, isolated, stopped v1 profile selected by
  ``QUANTIDE_CONFIG_HOME`` (default scope only), then verifies that same bundle
  read-only from its bytes and reports the result.
- ``millionaire backup verify --bundle PATH`` only re-verifies an existing
  candidate bundle read-only.
- ``millionaire backup activity`` only reports whether that profile is provably
  stopped.

Default market data is never copied. ``--include-data`` and any other
unsupported option are refused before any write, so the command can never
silently omit market data while claiming to include it. A missing ``--output``
is refused before the source is read: no safe default output location is
implemented, and neither the current working directory nor the system temporary
directory counts as a durable backup target.

The source profile is not modified: no directory, log, SQLite file or setting is
created in it, and every existing file keeps its bytes. The stop precondition
holds the project's real kernel locks for the whole operation: the service
instance lock (``.quantide.pid.lock``, the exact lock ``acquire_instance_guard``
owns), the initialization lock and any existing migration lock. A running
service, a concurrent initializer or a concurrent migrator is therefore refused
instead of being guessed at from a port, a PID or a missing WAL file. When a
lock file is missing, the hold creates that exact empty, project-owned
scaffolding file, keeps it for the whole backup, and removes it again only when
the path still names the same inode; the source directory is left
byte-identical.

Output follows the shared CLI envelope and the v0.6 exit codes:

* ``0`` success (candidate created and verified, or bundle verified);
* ``2`` invalid request / unsupported option / no initialized profile;
* ``4`` incompatible or unverifiable storage;
* ``5`` lock, disk or write failure.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir
from quantide.data.schema_guard import StorageState
from quantide.migrations.activity import (
    exclusive_profile,
    inspect_profile_activity,
)
from quantide.migrations.backup_bundle import (
    BundleError,
    create_profile_bundle,
    verify_profile_bundle,
)
from quantide.migrations.errors import StorageGateError
from quantide.migrations.startup import (
    DATABASE_FILE_NAME,
    StartupStorageError,
    inspect_startup_profile,
)
from quantide.service.cli_envelope import envelope
from quantide.service.upgrade_cli import (
    EXIT_CURRENT,
    EXIT_INCOMPATIBLE,
    EXIT_LOCKED,
    EXIT_REQUEST,
)

EXIT_WRITE_FAILED = 5

_UNSUPPORTED_OPTIONS = ("include_data",)


class BackupRequestError(ValueError):
    """The caller asked for an unsupported or unsafe backup request."""

    def __init__(self, message: str, *, code: str = "INVALID_REQUEST") -> None:
        super().__init__(message)
        self.code = code


def _request_envelope(command: str, message: str, code: str) -> tuple[dict[str, Any], int]:
    return (
        envelope(
            command,
            ok=False,
            status="ERROR",
            exit_code=EXIT_REQUEST,
            diagnostics=[{"code": code, "message": message}],
        ),
        EXIT_REQUEST,
    )


def _state_exit_code(state: StorageState | str) -> int:
    text = str(state)
    if text == str(StorageState.LOCKED):
        return EXIT_LOCKED
    if text in {str(StorageState.EMPTY), str(StorageState.MISSING)}:
        return EXIT_REQUEST
    return EXIT_INCOMPATIBLE


def _storage_envelope(
    command: str, message: str, *, state: StorageState | str
) -> tuple[dict[str, Any], int]:
    exit_code = _state_exit_code(state)
    if exit_code == EXIT_LOCKED:
        return _lock_envelope(command, message)
    return (
        envelope(
            command,
            ok=False,
            status=str(state),
            exit_code=exit_code,
            diagnostics=[{"code": str(state), "message": message}],
        ),
        exit_code,
    )


def _lock_envelope(command: str, message: str) -> tuple[dict[str, Any], int]:
    return (
        envelope(
            command,
            ok=False,
            status="LOCKED",
            exit_code=EXIT_LOCKED,
            diagnostics=[{"code": "LOCKED", "message": message}],
        ),
        EXIT_LOCKED,
    )


def _write_envelope(command: str, message: str, code: str) -> tuple[dict[str, Any], int]:
    return (
        envelope(
            command,
            ok=False,
            status="ERROR",
            exit_code=EXIT_WRITE_FAILED,
            diagnostics=[{"code": code, "message": message}],
        ),
        EXIT_WRITE_FAILED,
    )


def _unsupported_options(args: Any) -> str | None:
    for name in _UNSUPPORTED_OPTIONS:
        if getattr(args, name, False):
            return (
                "尚未实现全量行情备份；--include-data 会被拒绝而不是静默漏掉行情。"
                "默认范围不包含行情数据。"
            )
    return None


def _require_output(args: Any) -> Path:
    value = getattr(args, "output", None)
    if not value:
        raise BackupRequestError(
            "缺少 --output：必须显式指定一个仓外、父目录已存在且尚不存在的"
            "备份目标；当前工作目录和系统临时目录不是持久备份位置，"
            "命令不会自动选择或创建默认目录。"
            '示例：millionaire backup --output "$HOME/millionaire-backup-YYYYMMDD"。'
            "目标不能包含 ..，不能经过用户创建的符号链接，"
            "也不能与 profile、用户工作区或源码树重叠。",
            code="MISSING_OUTPUT",
        )
    return Path(value)


def _source_profile() -> tuple[Path, Path]:
    """Resolve the explicit isolated profile, refusing anything not CURRENT."""
    config_home = get_app_config_dir()
    profile = inspect_startup_profile(config_home, db_path=config_home / DATABASE_FILE_NAME)
    if profile.fresh or profile.inspection is None:
        raise _NotCurrent(StorageState.MISSING, "尚未建立可用的 v1 profile")
    inspection = profile.inspection
    if inspection.state is not StorageState.CURRENT or not inspection.checksums_verified:
        raise _NotCurrent(inspection.state, inspection.detail or "存储 profile 不是 CURRENT")
    if profile.data_home is None:
        raise _NotCurrent(StorageState.UNKNOWN, "无法确定该 profile 的数据目录")
    return config_home, profile.data_home


class _NotCurrent(Exception):
    def __init__(self, state: StorageState | str, detail: str) -> None:
        super().__init__(detail)
        self.state = state
        self.detail = detail


def _candidate_data(manifest: Any, *, output: Path, verify_only: bool = False) -> dict[str, Any]:
    summary = manifest.summary()
    return {
        "scope": summary["scope"],
        "bundle_version": summary["bundle_version"],
        "profile_layout": summary["profile_layout"],
        "complete_backup": summary["complete_backup"],
        "restore_ready": summary["restore_ready"],
        "output": str(output),
        "created_at": summary["created_at"],
        "versions": summary["versions"],
        "core_files": summary["core_files"],
        "user_files": summary["user_files"],
        "workspaces": summary["workspaces"],
        "excluded": summary["excluded"],
        "limitations": summary["limitations"],
        "verified": True,
        "verify_only": verify_only,
    }


def _resolve_source(
    command: str,
) -> tuple[tuple[Path, Path] | None, tuple[dict[str, Any], int] | None]:
    try:
        return _source_profile(), None
    except _NotCurrent as error:
        return None, _storage_envelope(command, error.detail, state=error.state)
    except StartupStorageError as error:
        return None, _storage_envelope(command, error.detail, state=error.state)
    except (OSError, ValueError):
        return None, _storage_envelope(
            command, "无法读取该 profile，拒绝创建备份", state=StorageState.UNKNOWN
        )


def _bundle_failure(command: str, error: BundleError) -> tuple[dict[str, Any], int]:
    if error.state is StorageState.LOCKED:
        return _lock_envelope(command, error.detail)
    if error.stage in {"destination", "path"}:
        return _request_envelope(command, error.detail, "DESTINATION_REFUSED")
    if error.stage in {"source", "plan", "manifest", "verify"}:
        return _storage_envelope(command, error.detail, state=error.state)
    return _write_envelope(command, error.detail, "BACKUP_FAILED")


def _create_failure(command: str, error: BaseException) -> tuple[dict[str, Any], int]:
    if isinstance(error, BundleError):
        return _bundle_failure(command, error)
    if isinstance(error, StorageGateError):
        return _storage_envelope(command, error.detail, state=error.state)
    return _write_envelope(command, "写入候选包失败，未完成", "BACKUP_FAILED")


def backup_create(args: Any) -> tuple[dict[str, Any], int]:
    """Create and independently verify one candidate bundle for the profile."""
    command = "backup"
    unsupported = _unsupported_options(args)
    if unsupported is not None:
        return _request_envelope(command, unsupported, "UNSUPPORTED_OPTION")
    try:
        output = _require_output(args)
    except BackupRequestError as error:
        return _request_envelope(command, str(error), error.code)

    profile, failure = _resolve_source(command)
    if failure is not None:
        return failure
    assert profile is not None
    config_home, data_home = profile
    try:
        with exclusive_profile(config_home, data_home):
            created = create_profile_bundle(config_home, data_home, output)
    except (BundleError, StorageGateError, OSError) as error:
        return _create_failure(command, error)

    # Independent read-only verification of the published bytes.
    try:
        verified = verify_profile_bundle(created.root)
    except BundleError as error:
        return _storage_envelope(command, "候选包在创建后未通过独立验包", state=error.state)

    data = _candidate_data(verified, output=output)
    payload = envelope(
        command,
        ok=True,
        status="VERIFIED",
        exit_code=EXIT_CURRENT,
        data=data,
    )
    return payload, EXIT_CURRENT


def backup_verify(args: Any) -> tuple[dict[str, Any], int]:
    """Read-only verification of an existing candidate bundle."""
    command = "backup.verify"
    unsupported = _unsupported_options(args)
    if unsupported is not None:
        return _request_envelope(command, unsupported, "UNSUPPORTED_OPTION")
    if getattr(args, "output", None):
        return _request_envelope(
            command, "verify 只接受 --bundle，不接受 --output", "UNSUPPORTED_OPTION"
        )
    bundle = getattr(args, "bundle", None)
    if not bundle:
        return _request_envelope(command, "必须通过 --bundle 指定候选包根", "MISSING_BUNDLE")
    try:
        verified = verify_profile_bundle(Path(bundle))
    except BundleError as error:
        if error.stage in {"path", "manifest"} and error.state is StorageState.MISSING:
            return _request_envelope(command, error.detail, "BUNDLE_NOT_FOUND")
        return _storage_envelope(command, error.detail, state=error.state)
    except (OSError, ValueError):
        return _storage_envelope(command, "无法读取候选包", state=StorageState.UNKNOWN)
    data = _candidate_data(verified, output=Path(bundle), verify_only=True)
    return (
        envelope(command, ok=True, status="VERIFIED", exit_code=EXIT_CURRENT, data=data),
        EXIT_CURRENT,
    )


def activity_payload(args: Any) -> tuple[dict[str, Any], int]:
    """Report whether the explicit profile is provably stopped (read-only)."""
    command = "backup.activity"
    unsupported = _unsupported_options(args)
    if unsupported is not None:
        return _request_envelope(command, unsupported, "UNSUPPORTED_OPTION")
    if getattr(args, "output", None):
        return _request_envelope(command, "activity 只读，不接受 --output", "UNSUPPORTED_OPTION")
    try:
        config_home, data_home = _source_profile()
    except _NotCurrent as error:
        return _storage_envelope(command, error.detail, state=error.state)
    except StartupStorageError as error:
        return _storage_envelope(command, error.detail, state=error.state)
    activity = inspect_profile_activity(config_home, data_home)
    data = {
        "state": activity.state.value,
        "stopped": activity.stopped,
        "held": list(activity.held),
        "unknown": list(activity.unknown),
    }
    return (
        envelope(
            command,
            ok=activity.stopped,
            status=activity.state.value,
            exit_code=EXIT_CURRENT if activity.stopped else EXIT_LOCKED,
            data=data,
        ),
        EXIT_CURRENT if activity.stopped else EXIT_LOCKED,
    )


_EXCLUSION_LABELS = {
    "default_excluded_market_data": "默认排除行情数据（本次不备份行情）",
    "lock": "运行期锁文件（不承载业务数据）",
    "logs": "开发/运行日志",
    "rebuildable_cache": "可重建缓存",
    "ephemeral": "临时状态",
    "secret": "会话密钥（不读取、不复制）",
    "local_target_registry": "本机 Agent 导出目标登记（不读取内容）",
}


def _render_exclusions(excluded: list[dict[str, Any]]) -> list[str]:
    if not excluded:
        return []
    lines = ["未纳入项:"]
    for item in excluded:
        reason = str(item.get("reason"))
        lines.append(f"- {item.get('path')}: {_EXCLUSION_LABELS.get(reason, reason)}")
    return lines


def _render_limitations(limitations: list[Any]) -> list[str]:
    if not limitations:
        return []
    return ["限制:", *(f"- {item}" for item in limitations)]


def _render_candidate(payload: dict[str, Any]) -> str:
    data = payload.get("data") or {}
    result = "已验证的候选包（不是完整备份）" if data.get("verified") else "候选包未通过复验"
    lines = [
        "Millionaire backup",
        f"结果: {result}",
        f"状态: {payload.get('status')}",
        f"范围: {data.get('scope')}（默认范围，不含行情数据）",
        f"包格式: v{data.get('bundle_version')}  profile 根布局: {data.get('profile_layout')}",
        f"输出: {data.get('output')}",
        (
            f"complete_backup: {data.get('complete_backup')}  "
            f"restore_ready: {data.get('restore_ready')}"
        ),
        f"独立验包: {'通过' if data.get('verified') else '未通过'}",
        (
            "存储版本: "
            f"数据库 v{(data.get('versions') or {}).get('db_schema', '未知')}，"
            f"配置 v{(data.get('versions') or {}).get('config', '未知')}，"
            f"数据布局 v{(data.get('versions') or {}).get('data_layout', '未知')}"
        ),
        (
            f"核心文件: {len(data.get('core_files') or [])} 个  "
            f"用户文件: {len(data.get('user_files') or [])} 个"
        ),
    ]
    lines.extend(_render_exclusions(data.get("excluded") or []))
    lines.extend(_render_limitations(data.get("limitations") or []))
    if not data.get("verify_only"):
        lines.append(
            "停止前置条件: 未检测到运行中服务/初始化/迁移，"
            "备份期间持有该 profile 的实例锁与初始化锁。"
        )
    lines.append("提示: 该候选包不能用于 migrate apply 或安装器升级；生产恢复与迁移执行另行发布。")
    return "\n".join(lines)


def _render_activity(payload: dict[str, Any]) -> str:
    data = payload.get("data") or {}
    stopped = bool(data.get("stopped"))
    lines = [
        "Millionaire backup activity",
        f"状态: {data.get('state')}",
        "结论: "
        + ("profile 已停止，可创建冷备份" if stopped else "profile 未证明停止，拒绝冷备份"),
    ]
    held = data.get("held") or []
    if held:
        lines.append("活动锁: " + ", ".join(str(item) for item in held))
    unknown = data.get("unknown") or []
    if unknown:
        lines.append("无法判定的锁: " + ", ".join(str(item) for item in unknown))
    return "\n".join(lines)


def _render_error(payload: dict[str, Any]) -> str:
    diagnostics = payload.get("diagnostics") or [{}]
    first = diagnostics[0]
    message = first.get("message") or payload.get("status")
    return f"{payload.get('status')}: {message}"


def render_text(payload: dict[str, Any]) -> str:
    if payload.get("command") == "backup.activity" and payload.get("data"):
        return _render_activity(payload)
    if payload.get("ok"):
        return _render_candidate(payload)
    return _render_error(payload)


__all__ = [
    "BackupRequestError",
    "activity_payload",
    "backup_create",
    "backup_verify",
    "render_text",
]
