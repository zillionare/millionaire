"""Read-only ``doctor`` and ``migrate check`` storage diagnostics.

Both commands deliberately avoid the research runtime, Web imports, SQLite
initialization and every write path. They reuse the same strict startup profile
locator and full production profile inspection that the web factory uses, then
plan migrations against the frozen production registry.

This module is the read-only slice only: it does not import the Skill CLI, the
backup CLI or the migrate-apply path. ``doctor``/``migrate check`` therefore
never open a writable connection to the source profile.

Exit codes follow the v0.6 upgrade contract:

* ``0`` CURRENT / success;
* ``2`` invalid request or no initialized profile (``EMPTY`` / ``MISSING``);
* ``3`` ``MIGRATION_REQUIRED``;
* ``4`` incompatible or unverifiable storage;
* ``5`` profile lock held (or another execution/disk failure).

``EMPTY``/``MISSING`` are mapped to ``2`` because the contract only defines
``0`` as "CURRENT or success" and treats ``4`` as an incompatible *existing*
profile. Reporting a missing profile as success would falsely claim that a
migration check passed, so it is rejected as a not-ready configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from quantide.config.paths import get_app_config_dir
from quantide.data.schema_guard import (
    SchemaInspection,
    StorageInspection,
    StorageState,
)
from quantide.migrations.baseline import PRODUCTION_REGISTRY
from quantide.migrations.registry import Migration, MigrationRegistry
from quantide.migrations.runner import MigrationError, plan_migrations
from quantide.migrations.startup import (
    DATABASE_FILE_NAME,
    StartupProfile,
    StartupStorageError,
    inspect_startup_profile,
)
from quantide.service.cli_envelope import envelope
from quantide.storage_versions import VersionInfo, get_version_info

EXIT_CURRENT = 0
EXIT_REQUEST = 2
EXIT_MIGRATION_REQUIRED = 3
EXIT_INCOMPATIBLE = 4
EXIT_LOCKED = 5

_EXIT_BY_STATE = {
    StorageState.CURRENT: EXIT_CURRENT,
    StorageState.MIGRATION_REQUIRED: EXIT_MIGRATION_REQUIRED,
    StorageState.EMPTY: EXIT_REQUEST,
    StorageState.MISSING: EXIT_REQUEST,
    StorageState.LOCKED: EXIT_LOCKED,
}

_NEXT_STEP = {
    StorageState.EMPTY: (
        "尚未建立可用的 v0.6 存储 profile。请通过首次启动向导完成初始化；"
        "本检查不会创建数据库或清单，也不会执行迁移。"
    ),
    StorageState.MISSING: (
        "尚未建立可用的 v0.6 存储 profile。请通过首次启动向导完成初始化；"
        "本检查不会创建数据库或清单，也不会执行迁移。"
    ),
    StorageState.MIGRATION_REQUIRED: (
        "数据库需要迁移。请先停止服务并运行 millionaire backup --output PATH 生成候选包"
        "（PATH 为仓外、父目录已存在且尚不存在的新目标），"
        "再运行 millionaire migrate apply --backup-dir PATH。apply 会独立核验"
        "该包属于当前 profile、版本与业务状态，并持有停服/迁移锁后才写入；"
        "备份不合格或锁被占用时拒绝且不修改数据库。"
    ),
    StorageState.DATABASE_NEWER: (
        "数据库来自更新版本的 Millionaire，当前程序拒绝降级。"
        "请安装与该数据版本匹配的新版程序；不要用当前版本继续写入。"
    ),
    StorageState.CONFIG_NEWER: (
        "配置清单版本高于当前程序支持版本。请安装匹配的新版程序，"
        "或从升级前的完整备份恢复；不要在旧程序上继续写入。"
    ),
    StorageState.DATA_LAYOUT_NEWER: (
        "数据布局版本高于当前程序支持版本。请安装匹配的新版程序，"
        "或从升级前的完整备份恢复；不要在旧程序上继续写入。"
    ),
    StorageState.CHECKSUM_MISMATCH: (
        "已应用迁移记录与当前程序内置的校验和不一致。请停止写入，"
        "使用升级前的完整备份恢复，或联系支持确认匹配的程序版本。"
    ),
    StorageState.VERSION_TABLE_INCONSISTENT: (
        "数据库、配置清单或数据清单不一致，或属于不同的 profile。"
        "请保留现场，使用同一时间点的完整备份恢复；不要手工编辑清单或迁移记录。"
    ),
    StorageState.UNKNOWN: (
        "无法安全判定存储状态，可能是未合并的 WAL、半成品 profile、权限或损坏。"
        "本检查不会创建 sidecar、不会 checkpoint，也不会修改任何文件；"
        "请停止写入并保留现场后联系支持。"
    ),
    StorageState.LOCKED: (
        "另一个进程正在初始化或迁移该 profile。请等待其完成；本检查不会创建或改动锁文件。"
    ),
    StorageState.UNVERSIONED_LEGACY: (
        "检测到 v0.5 或更早的未版本化数据库。v0.6 不支持从该版本升级，"
        "也不提供 adopt 或补写版本。请保留原数据并使用兼容的旧版本，"
        "或在新的空目录完成 v0.6 全新安装后人工迁移业务数据。"
    ),
}


@dataclass(frozen=True)
class UpgradeDiagnosis:
    """One read-only storage diagnosis shared by doctor and migrate check."""

    state: StorageState
    detail: str
    inspection: StorageInspection | SchemaInspection | None
    pending: tuple[Migration, ...]
    target_version: int
    database_present: bool
    data_home_resolved: bool
    wizard_completed: bool

    @property
    def exit_code(self) -> int:
        return _EXIT_BY_STATE.get(self.state, EXIT_INCOMPATIBLE)

    @property
    def ok(self) -> bool:
        return self.state is StorageState.CURRENT


def _database_present(database: Path) -> bool:
    try:
        return database.exists() or database.is_symlink()
    except OSError:
        return True


def _current_db_version(
    inspection: StorageInspection | SchemaInspection | None,
) -> int | None:
    if inspection is None:
        return None
    if isinstance(inspection, StorageInspection):
        return inspection.database.migration_version
    return inspection.migration_version


def _profile_versions(
    inspection: StorageInspection | SchemaInspection | None,
) -> tuple[int | None, int | None]:
    if not isinstance(inspection, StorageInspection):
        return None, None
    return inspection.config.version, inspection.data.version


def _diagnosis(
    state: StorageState,
    detail: str,
    inspection: StorageInspection | SchemaInspection | None,
    *,
    registry: MigrationRegistry,
    database_present: bool,
    data_home_resolved: bool,
    wizard_completed: bool,
    pending: tuple[Migration, ...] = (),
    target_version: int | None = None,
) -> UpgradeDiagnosis:
    return UpgradeDiagnosis(
        state=state,
        detail=detail,
        inspection=inspection,
        pending=pending,
        target_version=target_version or registry.latest_version,
        database_present=database_present,
        data_home_resolved=data_home_resolved,
        wizard_completed=wizard_completed,
    )


def _fresh_diagnosis(
    profile: StartupProfile,
    *,
    registry: MigrationRegistry,
    database_present: bool,
) -> UpgradeDiagnosis:
    inspection = profile.inspection
    state = inspection.state if isinstance(inspection, StorageInspection) else StorageState.MISSING
    detail = ""
    if inspection is not None and inspection.state is not StorageState.MISSING:
        detail = inspection.detail
    return _diagnosis(
        state,
        detail,
        inspection,
        registry=registry,
        database_present=database_present,
        data_home_resolved=False,
        wizard_completed=False,
    )


def _blocked_diagnosis(
    profile: StartupProfile,
    *,
    registry: MigrationRegistry,
    database_present: bool,
) -> UpgradeDiagnosis:
    inspection = profile.inspection
    state = inspection.state if inspection is not None else StorageState.UNKNOWN
    detail = inspection.detail if inspection is not None else "启动守卫未返回可用的存储检查结果"
    return _diagnosis(
        state,
        detail,
        inspection,
        registry=registry,
        database_present=database_present,
        data_home_resolved=profile.data_home is not None,
        wizard_completed=profile.initialized,
    )


def _plan_current_diagnosis(
    profile: StartupProfile,
    database: Path,
    *,
    registry: MigrationRegistry,
    database_present: bool,
) -> UpgradeDiagnosis:
    inspection = profile.inspection
    try:
        plan = plan_migrations(database, registry=registry)
    except MigrationError as error:
        return _diagnosis(
            _coerce_state(error.state),
            error.detail,
            inspection,
            registry=registry,
            database_present=database_present,
            data_home_resolved=profile.data_home is not None,
            wizard_completed=profile.initialized,
        )
    detail = plan.detail
    if not detail and isinstance(inspection, StorageInspection):
        detail = inspection.detail
    return _diagnosis(
        plan.state,
        detail,
        inspection,
        registry=registry,
        database_present=database_present,
        data_home_resolved=profile.data_home is not None,
        wizard_completed=profile.initialized,
        pending=plan.pending,
        target_version=plan.target_version,
    )


def _diagnosis_for_profile(
    profile: StartupProfile,
    database: Path,
    *,
    registry: MigrationRegistry,
    database_present: bool,
) -> UpgradeDiagnosis:
    inspection = profile.inspection
    if profile.fresh:
        return _fresh_diagnosis(profile, registry=registry, database_present=database_present)
    if (
        not isinstance(inspection, StorageInspection)
        or inspection.state is not StorageState.CURRENT
    ):
        return _blocked_diagnosis(profile, registry=registry, database_present=database_present)
    return _plan_current_diagnosis(
        profile,
        database,
        registry=registry,
        database_present=database_present,
    )


def diagnose(
    config_home: str | Path | None = None,
    *,
    registry: MigrationRegistry = PRODUCTION_REGISTRY,
) -> UpgradeDiagnosis:
    """Return the read-only state of the configured profile.

    ``registry`` is an explicit input so tests can exercise a test-only
    v1 -> v2 plan. The production CLI never passes anything but
    :data:`PRODUCTION_REGISTRY`.
    """
    try:
        home = Path(config_home) if config_home is not None else get_app_config_dir()
    except (OSError, ValueError) as error:
        return _diagnosis(
            StorageState.UNKNOWN,
            f"只读检查失败：{type(error).__name__}",
            None,
            registry=registry,
            database_present=False,
            data_home_resolved=False,
            wizard_completed=False,
        )
    database = home / DATABASE_FILE_NAME
    present = _database_present(database)
    try:
        profile = inspect_startup_profile(home, db_path=database)
    except StartupStorageError as error:
        return _diagnosis(
            _coerce_state(error.state),
            error.detail,
            error.inspection,
            registry=registry,
            database_present=present,
            data_home_resolved=False,
            wizard_completed=False,
        )
    except (OSError, ValueError) as error:
        return _diagnosis(
            StorageState.UNKNOWN,
            f"只读检查失败：{type(error).__name__}",
            None,
            registry=registry,
            database_present=present,
            data_home_resolved=False,
            wizard_completed=False,
        )
    return _diagnosis_for_profile(
        profile,
        database,
        registry=registry,
        database_present=present,
    )


def _coerce_state(value: object) -> StorageState:
    try:
        return StorageState(str(value))
    except ValueError:
        return StorageState.UNKNOWN


def _safe_detail(value: str) -> str:
    """Keep curated diagnostics while refusing anything path-like."""
    text = str(value or "").strip()
    if not text or len(text) > 240:
        return ""
    forbidden = ("/", "\\", "~", "C:", ".config", ".local", "file:")
    return "" if any(token in text for token in forbidden) else text


def _diagnostic(diagnosis: UpgradeDiagnosis) -> list[dict[str, Any]]:
    if diagnosis.state is StorageState.CURRENT:
        detail = _safe_detail(diagnosis.detail)
        return [{"code": "PROFILE_WARNING", "message": detail}] if detail else []
    message = _NEXT_STEP.get(
        diagnosis.state,
        "存储状态不允许继续；本检查未修改任何文件。",
    )
    detail = _safe_detail(diagnosis.detail)
    if detail and detail not in message:
        message = f"{message}（{detail}）"
    return [{"code": diagnosis.state.value, "message": message}]


def _payload(
    command: str,
    diagnosis: UpgradeDiagnosis,
    versions: VersionInfo,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    config_version, data_layout_version = _profile_versions(diagnosis.inspection)
    pending = [
        {
            "version": migration.version,
            "name": migration.name,
            "checksum": migration.checksum,
        }
        for migration in diagnosis.pending
    ]
    data = {
        "app_version": versions.app_version,
        "db_schema": _current_db_version(diagnosis.inspection),
        "target_db_schema": diagnosis.target_version,
        "config": config_version,
        "data_layout": data_layout_version,
        "pending": pending,
        "backup_required": bool(pending),
        "wizard_completed": diagnosis.wizard_completed,
        "database_present": diagnosis.database_present,
        "data_home_resolved": diagnosis.data_home_resolved,
        "versions": {
            "app": versions.app_version,
            "storage": {
                "db_schema": versions.db_schema_version,
                "config": versions.config_version,
                "data_layout": versions.data_layout_version,
            },
            "model_format": versions.model_format_version,
            "plugin_api": versions.plugin_api_version,
            "cli_schema": versions.cli_schema_version,
            "skill": versions.skill_version,
        },
    }
    return envelope(
        command,
        ok=diagnosis.ok,
        status=diagnosis.state.value,
        exit_code=diagnosis.exit_code,
        data=data,
        diagnostics=[*_diagnostic(diagnosis), *(diagnostics or [])],
    )


def doctor_payload(
    *,
    config_home: str | Path | None = None,
    registry: MigrationRegistry = PRODUCTION_REGISTRY,
) -> tuple[dict[str, Any], int]:
    """Build the read-only ``doctor`` envelope without touching the profile."""
    from quantide.service.skill_cli import skill_diagnostics

    diagnosis = diagnose(config_home, registry=registry)
    return (
        _payload(
            "doctor",
            diagnosis,
            get_version_info(),
            diagnostics=skill_diagnostics(config_home),
        ),
        diagnosis.exit_code,
    )


def migrate_check_payload(
    *,
    config_home: str | Path | None = None,
    registry: MigrationRegistry = PRODUCTION_REGISTRY,
) -> tuple[dict[str, Any], int]:
    """Build the read-only ``migrate check`` envelope."""
    from quantide.service.skill_cli import skill_diagnostics

    diagnosis = diagnose(config_home, registry=registry)
    return (
        _payload(
            "migrate.check",
            diagnosis,
            get_version_info(),
            diagnostics=skill_diagnostics(config_home),
        ),
        diagnosis.exit_code,
    )


def _header_lines(payload: dict[str, Any]) -> list[str]:
    data = payload.get("data") or {}
    versions = data.get("versions") or {}
    storage = versions.get("storage") or {}
    skill = versions.get("skill") or "未知（未找到随包技能）"
    return [
        f"Millionaire {payload.get('command', 'doctor')}",
        f"应用版本: {data.get('app_version') or '未知'}",
        (
            f"存储版本: 数据库 v{data.get('db_schema') or '未知'} "
            f"(目标 v{data.get('target_db_schema') or '未知'})，"
            f"配置 v{data.get('config') or '未知'}，"
            f"数据布局 v{data.get('data_layout') or '未知'}"
        ),
        (
            f"程序事实: 数据库 v{storage.get('db_schema', '未知')}，"
            f"配置 v{storage.get('config', '未知')}，"
            f"数据布局 v{storage.get('data_layout', '未知')}"
        ),
        (
            f"模型格式: v{versions.get('model_format', '未知')}  "
            f"插件契约: v{versions.get('plugin_api', '未知')}  "
            f"CLI schema: {versions.get('cli_schema', '未知')}"
        ),
        f"Skill 版本: {skill}",
        f"状态: {payload.get('status')}",
    ]


_COMPUTED_PENDING_STATES = frozenset(
    {StorageState.CURRENT.value, "MIGRATED", "MIGRATION_REQUIRED", "FAILED"}
)


def _pending_lines(data: dict[str, Any], status: str) -> list[str]:
    pending = data.get("pending") or []
    if not pending:
        if status in _COMPUTED_PENDING_STATES:
            return ["待执行迁移: 无"]
        return ["待执行迁移: 未计算（存储状态不是 CURRENT）"]
    lines = ["待执行迁移:"]
    for migration in pending:
        lines.append(
            f"- v{migration.get('version')} {migration.get('name')} ({migration.get('checksum')})"
        )
    return lines


def _diagnostic_lines(diagnostics: list[dict[str, Any]]) -> list[str]:
    if not diagnostics:
        return []
    lines = ["", "诊断:"]
    for item in diagnostics:
        lines.append(f"- {item.get('code')}: {item.get('message')}")
    return lines


def render_text(payload: dict[str, Any]) -> str:
    """Render a compact, actionable Chinese report for non-JSON output."""
    data = payload.get("data") or {}
    diagnostics = payload.get("diagnostics") or []
    status = str(payload.get("status", ""))
    lines = [
        *_header_lines(payload),
        *_pending_lines(data, status),
        *_diagnostic_lines(diagnostics),
    ]
    return "\n".join(lines)


__all__ = [
    "EXIT_CURRENT",
    "EXIT_INCOMPATIBLE",
    "EXIT_LOCKED",
    "EXIT_MIGRATION_REQUIRED",
    "EXIT_REQUEST",
    "UpgradeDiagnosis",
    "diagnose",
    "doctor_payload",
    "migrate_check_payload",
    "render_text",
]
