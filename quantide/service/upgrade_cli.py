"""Read-only ``doctor`` and ``migrate check`` storage diagnostics.

Both commands deliberately avoid the research runtime, Web imports, SQLite
initialization and every write path. They reuse the same strict startup profile
locator and full production profile inspection that the web factory uses, then
plan migrations against the frozen production registry.

No production successor migration exists yet, so a current v1 profile always
has an empty pending list. A test-only registry may be injected into the service
functions below; the CLI itself always uses :data:`PRODUCTION_REGISTRY`.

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
        "数据库需要迁移。请先停止服务并运行 millionaire backup --output PATH 生成候选包，"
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
    skill_diagnostics: list[dict[str, Any]] | None = None,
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
        diagnostics=[*_diagnostic(diagnosis), *(skill_diagnostics or [])],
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
            skill_diagnostics(config_home),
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
            skill_diagnostics(config_home),
        ),
        diagnosis.exit_code,
    )


_APPLY_MISSING_BACKUP = (
    "migrate apply 需要 --backup-dir PATH，且该目录必须是已核验的迁前备份；"
    "没有备份就不执行迁移。数据库未改动，也未创建备份目录。"
)


def _apply_extra(diagnosis: UpgradeDiagnosis, backup_dir: str | None) -> dict[str, Any]:
    version = _current_db_version(diagnosis.inspection)
    return {
        "from_version": version,
        "to_version": version,
        "applied": [],
        "backup_dir": backup_dir,
        "backup_created": False,
        "backup_verified": False,
        "source_modified": False,
        "lock_acquired": False,
    }


def _resolve_homes(
    config_home: str | Path | None,
) -> tuple[Path, Path] | None:
    """Resolve the stopped profile's config and data roots, or ``None``."""
    try:
        home = Path(config_home) if config_home is not None else get_app_config_dir()
        profile = inspect_startup_profile(home, db_path=home / DATABASE_FILE_NAME)
    except (OSError, ValueError, StartupStorageError):
        return None
    if profile.data_home is None:
        return None
    return profile.config_home, profile.data_home


def _remaining_pending(
    config_home: str | Path | None, registry: MigrationRegistry
) -> list[dict[str, Any]]:
    """Return the pending steps left after a write, using the same registry."""
    from quantide.migrations.runner import MigrationError, plan_migrations

    if config_home is None:
        return []
    try:
        plan = plan_migrations(Path(config_home) / DATABASE_FILE_NAME, registry=registry)
    except MigrationError:
        return []
    return [
        {
            "version": migration.version,
            "name": migration.name,
            "checksum": migration.checksum,
        }
        for migration in plan.pending
    ]


def _apply_success(
    payload: dict[str, Any],
    outcome: Any,
    *,
    config_home: str | Path | None,
    registry: MigrationRegistry,
) -> tuple[dict[str, Any], int]:
    data = payload["data"]
    data.update(
        {
            "db_schema": outcome.to_version,
            "target_db_schema": outcome.to_version,
            "from_version": outcome.from_version,
            "to_version": outcome.to_version,
            "applied": list(outcome.applied),
            "backup_verified": outcome.backup is not None,
            "source_modified": outcome.source_modified,
            "lock_acquired": bool(outcome.applied),
            "duration_ms": outcome.duration_ms,
        }
    )
    # Re-plan against the same registry after the write so ``pending`` and the
    # rendered text describe what is actually left, not the pre-migration plan.
    # The production startup guard only knows v1, so a test registry's post-write
    # state is read straight from the migration plan instead of that guard.
    pending = _remaining_pending(config_home, registry)
    data["pending"] = pending
    data["backup_required"] = bool(pending)
    if pending:
        payload["diagnostics"] = [
            {
                "code": "MIGRATION_REQUIRED",
                "message": "仍有待执行迁移步骤；本次已提交的步骤见 applied。",
            }
        ]
    else:
        payload["diagnostics"] = []
    payload["status"] = "MIGRATED"
    payload["ok"] = True
    payload["exit_code"] = EXIT_CURRENT
    return payload, EXIT_CURRENT


def _apply_refusal(
    payload: dict[str, Any],
    refusal: Any,
    *,
    config_home: str | Path | None,
    registry: MigrationRegistry,
) -> tuple[dict[str, Any], int]:
    status = {
        "LOCKED": "LOCKED",
        "MIGRATION_FAILED": "FAILED",
        "ACTIVITY_UNKNOWN": "UNKNOWN",
    }.get(refusal.code, "MIGRATION_REQUIRED")
    payload["status"] = status
    payload["ok"] = False
    payload["exit_code"] = refusal.exit_code
    data = payload["data"]
    data.update(
        {
            "from_version": refusal.from_version,
            "to_version": refusal.stored_version,
            "db_schema": refusal.stored_version,
            "applied": list(refusal.applied),
            "backup_verified": refusal.backup_verified,
            "source_modified": refusal.source_modified,
            "lock_acquired": refusal.lock_acquired,
            "rolled_back": refusal.rolled_back,
            "failed_stage": refusal.stage,
        }
    )
    # After a partial commit, report only the steps that are actually left.
    if refusal.applied:
        pending = _remaining_pending(config_home, registry)
        data["pending"] = pending
        data["backup_required"] = bool(pending)
    payload["diagnostics"] = [{"code": refusal.code, "message": refusal.detail}]
    return payload, refusal.exit_code


def migrate_apply_payload(
    *,
    config_home: str | Path | None = None,
    registry: MigrationRegistry = PRODUCTION_REGISTRY,
    backup_dir: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Build the ``migrate apply`` envelope and, when eligible, really apply.

    ``CURRENT`` is a real no-op: the pending list is empty, nothing is created
    or rewritten, and the caller-supplied ``--backup-dir`` is echoed but never
    created. ``MIGRATION_REQUIRED`` only writes when all of the following hold:
    ``--backup-dir`` is supplied, the bundle is independently proven to belong
    to this profile at the plan's current version and current business state,
    and the profile stop locks plus the canonical migration lock are held. On
    success the status is ``MIGRATED`` with the real ``from``/``to`` versions
    and ``applied`` names. Any refusal (missing/invalid/mismatched backup,
    held lock, activity unknown, or a failed migration that rolled back) keeps
    the source untouched and reports why. No registry injection is exposed
    through the CLI; the production registry is the only one used there.
    """
    diagnosis = diagnose(config_home, registry=registry)
    payload = _payload("migrate.apply", diagnosis, get_version_info())
    payload["data"].update(_apply_extra(diagnosis, backup_dir))
    if diagnosis.state is StorageState.CURRENT:
        payload["status"] = "CURRENT"
        payload["ok"] = True
        payload["exit_code"] = EXIT_CURRENT
        return payload, EXIT_CURRENT
    if diagnosis.state is not StorageState.MIGRATION_REQUIRED:
        return payload, diagnosis.exit_code
    if not backup_dir:
        payload["status"] = "MIGRATION_REQUIRED"
        payload["ok"] = False
        payload["exit_code"] = EXIT_REQUEST
        payload["diagnostics"] = [{"code": "MISSING_BACKUP_DIR", "message": _APPLY_MISSING_BACKUP}]
        return payload, EXIT_REQUEST

    homes = _resolve_homes(config_home)
    if homes is None:
        payload["status"] = "MIGRATION_REQUIRED"
        payload["ok"] = False
        payload["exit_code"] = EXIT_INCOMPATIBLE
        payload["diagnostics"] = [
            {
                "code": "PROFILE_UNRESOLVED",
                "message": "无法确定该 profile 的配置/数据目录，拒绝执行迁移，数据库未改动。",
            }
        ]
        return payload, EXIT_INCOMPATIBLE

    from quantide.service.migrate_apply import ApplyRefused, apply_pending_migrations

    config, data = homes
    try:
        outcome = apply_pending_migrations(
            config_home=config,
            data_home=data,
            database=config / DATABASE_FILE_NAME,
            backup_dir=Path(backup_dir),
            registry=registry,
        )
    except ApplyRefused as refusal:
        return _apply_refusal(payload, refusal, config_home=config, registry=registry)
    return _apply_success(payload, outcome, config_home=config, registry=registry)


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


def _applied_lines(data: dict[str, Any], status: str) -> list[str]:
    applied = data.get("applied") or []
    if not applied:
        return []
    lines = ["本次已提交迁移:"]
    for name in applied:
        lines.append(f"- {name}")
    if status == "FAILED":
        lines.append(
            "注意: 仅失败步骤回滚，上面已提交的步骤保留；当前数据库版本 v{}。".format(
                data.get("db_schema")
            )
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
        *_applied_lines(data, status),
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
    "migrate_apply_payload",
    "migrate_check_payload",
    "render_text",
]
