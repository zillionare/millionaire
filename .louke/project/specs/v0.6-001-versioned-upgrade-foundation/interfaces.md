# 版本化升级与存储演进 — 接口契约

- **Spec ID**：`v0.6-001-versioned-upgrade-foundation`
- **状态**：`Draft for review`。模块路径和字段名为建议契约，Review 后可调整；语义不得回退。
- **维护者定案（2026-12-03）**：v0.6 是首个支持版本化升级的正式发行版；v1 基线在 v0.6 全新安装时建立，升级支持从 v0.6 起的后续正式版本开始。v0.6 不支持从 v0.5 或更早版本升级，不提供 legacy/candidate adoption，不为旧库补写版本。
- **关联**：[主规格](spec.md)、[用户故事](story.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。

## 1. 版本事实源

建议新增 `quantide/storage_versions.py`：

```python
from dataclasses import dataclass

DB_SCHEMA_VERSION = 1
CONFIG_VERSION = 1
DATA_LAYOUT_VERSION = 1
PLUGIN_API_VERSION = 1
MODEL_FORMAT_VERSION = 1
MIN_SUPPORTED_DB_SCHEMA = 1
CLI_SCHEMA_VERSION = "1.0"
# 官方 Agent Skill 版本不在此硬编码：从已安装技能的 frontmatter 解析；
# 未安装技能时为 None。发布构建校验 skill_version == app_version。


@dataclass(frozen=True)
class VersionInfo:
    app_version: str
    db_schema_version: int
    config_version: int
    data_layout_version: int
    plugin_api_version: int
    model_format_version: int
    cli_schema_version: str
    skill_version: str | None
```

`skill_version` 与 `plugin_api_version` 的绑定校验见 §10.4。

- `app_version` 必须来自 `quantide.config.branding.get_runtime_version()`，不得再维护第二份手写应用版本；`quantide.__version__` 若保留为构建/源码回退，必须与 `pyproject.toml` 保持一致并由测试或发布核验守住。
- v0.6 全新安装时四个 storage 类版本固定为 `1`。
- `MIN_SUPPORTED_DB_SCHEMA` 指当前程序可迁移的最低版本；`DB_SCHEMA_VERSION` 指当前程序写入/要求的版本。
- 发布构建必须把 `pyproject.toml`、`quantide/__init__.py`、安装包 VERSION 与运行时版本统一到同一个正式版本号。

## 2. 数据库迁移表

```sql
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    checksum TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    app_version TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schema_migrations_applied_at
    ON schema_migrations(applied_at);
```

同时设置：

```sql
PRAGMA user_version = 1;
```

约束：

- `version` 连续、唯一、单调递增。
- `checksum` 是迁移步骤/模块源码的稳定 SHA-256；已发布后变更即失败。
- 迁移记录与 DDL/数据变更必须在同一事务内提交。
- `PRAGMA user_version` 必须与 `max(schema_migrations.version)` 一致；不一致时 fail-closed。
- `app_version` 记录首次应用该迁移的程序版本，便于诊断。

## 3. 迁移注册与执行接口

建议路径：`quantide/migrations/`（`registry.py`、`runner.py`、`v0001_baseline.py`）。

```python
from collections.abc import Callable
from dataclasses import dataclass
import sqlite3


@dataclass(frozen=True)
class MigrationContext:
    app_version: str
    config_dir: str
    data_home: str
    backup_dir: str
    dry_run: bool = False
    progress: Callable[[str, dict[str, object]], None] | None = None


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str
    apply: Callable[[sqlite3.Connection, MigrationContext], None]
    verify: Callable[[sqlite3.Connection, MigrationContext], None]


@dataclass(frozen=True)
class MigrationPlan:
    current_version: int
    target_version: int
    pending: tuple[Migration, ...]
    needs_backup: bool


@dataclass(frozen=True)
class MigrationResult:
    from_version: int
    to_version: int
    applied: tuple[str, ...]
    backup_dir: str | None
    duration_ms: int
```

迁移执行器必须：

1. 获取 `migration.lock`（建议 `filelock.FileLock`），跨平台且不依赖 PID 猜测。
2. 读取 `schema_migrations` 与 `PRAGMA user_version`，校验 checksum。
3. 生成 `MigrationPlan`；`check` 不提交任何写入。
4. `apply` 按版本顺序执行，每步：
   - 在事务中调用 `apply`；
   - 在同一事务写入 `schema_migrations`；
   - 在同一事务更新 `PRAGMA user_version`；
   - 在提交前调用只读 `verify`；verify 失败时整步事务回滚。
   - 只有 `apply`、记录、`user_version` 和 `verify` 全部成功后提交。
5. 任一步失败立即停止，返回失败版本、阶段、异常摘要、回滚结果和备份路径。
6. 不提供 down migration；恢复只能使用备份 + 旧程序。

建议错误枚举：

```python
class MigrationState(StrEnum):
    CURRENT = "CURRENT"
    MIGRATION_REQUIRED = "MIGRATION_REQUIRED"
    DATABASE_NEWER = "DATABASE_NEWER"
    CONFIG_NEWER = "CONFIG_NEWER"
    DATA_LAYOUT_NEWER = "DATA_LAYOUT_NEWER"
    UNVERSIONED_LEGACY = "UNVERSIONED_LEGACY"
    CHECKSUM_MISMATCH = "CHECKSUM_MISMATCH"
    VERSION_TABLE_INCONSISTENT = "VERSION_TABLE_INCONSISTENT"
    EMPTY = "EMPTY"
    MISSING = "MISSING"
    UNKNOWN = "UNKNOWN"
    LOCKED = "LOCKED"
    FAILED = "FAILED"
```

`EMPTY`/`MISSING` 只表示可以走全新初始化的空候选，绝不等于 `CURRENT`；`UNKNOWN` 表示现有资料不足以安全判定（例如只有部分 profile 文件，或数据库存在未合并的 WAL），必须 fail-closed。只读检查模块以 `StorageState` 暴露这些兼容状态；迁移执行器在后续工作包中可复用同一组值并补充 `LOCKED`/`FAILED`。

## 4. 启动兼容守卫

版本初筛入口：`quantide/data/schema_guard.py`。检查优先使用纯 `sqlite3`，针对显式文件路径或既有只读连接；不得调用会补列/建表的 `quantide/data/sqlite.py`，也不得创建目录、数据库、manifest、journal 或迁移锁。

```python
def inspect_database(path: Path, *, expected_checksums: Mapping[int, str] | None = None) -> SchemaInspection: ...
def inspect_connection(connection: sqlite3.Connection, *, expected_checksums: Mapping[int, str] | None = None) -> SchemaInspection: ...
def inspect_config_manifest(path: Path | None) -> ManifestInspection: ...
def inspect_data_manifest(path: Path | None) -> ManifestInspection: ...
def inspect_storage(
    db_path: Path,
    *,
    config_manifest_path: Path | None,
    data_manifest_path: Path | None,
    config_dir: Path | None = None,
    data_home: Path | None = None,
    expected_checksums: Mapping[int, str] | None = None,
) -> StorageInspection: ...
```

`inspect_storage` 只组合版本号与清单版本，是**版本级初筛**：返回 `CURRENT` 只说明版本标记一致，不代表 v1 业务表、索引、外键或严格清单合约成立，不能作为启动或 CLI 的最终依据。

完整且唯一的只读生产 profile 入口位于 `quantide/migrations/profile.py`：

```python
def inspect_production_profile(
    db_path: Path,
    *,
    config_manifest_path: Path | None,
    data_manifest_path: Path | None,
    config_dir: Path | None = None,
    data_home: Path | None = None,
) -> StorageInspection: ...
def require_current_profile(
    db_path: Path,
    *,
    config_manifest_path: Path | None,
    data_manifest_path: Path | None,
    config_dir: Path | None = None,
    data_home: Path | None = None,
) -> StorageInspection: ...  # 非 CURRENT 时抛 ProfileError
```

`inspect_production_profile` 一次读取数据库和每份清单：同一只读连接先核对 `schema_migrations`/`PRAGMA user_version` 与生产 registry checksum，再用冻结基线校验真实 v1 业务表、列、主键、外键和索引，最后对两份清单执行严格 v1 合约，并要求两份清单的 `profile_id` 存在、格式合法且相同。任何一项不通过都绝不返回 `CURRENT`。单份清单原语或版本初筛即使各自合法，也不能代替配对检查。以后的启动守卫和 CLI 必须调用该入口；`inspect_storage` 只保留为版本初筛。

配对边界：本轮的 `profile_id` 只绑定 `config_manifest.json` 与 `data_manifest.json`。数据库本身没有独立的 profile 标识，检查只验证它是结构、迁移历史和 checksum 合法的 v1 数据库；单独替换一张同样合法的 SQLite 文件不在本轮检测范围内，也不证明账户、配置内容或数据归属。备份/还原、联机一致性和安全认证同样不在本轮范围。

全新初始化入口（同目录与 config/data 分离目录）：

```python
def initialize_v1_profile(
    directory: Path,
    *,
    data_home: Path | None = None,
    app_version: str | None = None,
    lock_timeout: float = 30.0,
) -> InitializedProfile: ...  # 非法/半成品时抛 ProfileInitError(stage=...)
```

`directory` 是 config home，存放 `quantide.db` 和 `config_manifest.json`；`data_home` 存放 `data_manifest.json`，省略时与 config home 相同，保持原同目录调用兼容。分离时两个根必须互不包含；两个根分别解析并拒绝源码树别名、非目录和嵌套形态，且都确认全新后才允许写。已有完整 `CURRENT` 时只读返回且三文件字节不变；其他既有内容一律拒绝且不写。首次创建对每个根使用唯一约定的空 `.lock` 文件加 filelock，按规范化路径稳定顺序取得并在锁后复查；不同 config home 共用同一 data home 时不会抢用既有 `data_manifest`。失败按阶段报告，已发布文件保留为不可启动的半成品，不清理、不自动修复。跨目录/跨文件系统不宣称三文件原子。生产启动/CLI、健康、安装器和备份接线不在本轮范围。

Web 启动守卫（首片）：

```python
def inspect_startup_profile(
    config_home: str | Path,
    *,
    db_path: str | Path | None = None,
) -> StartupProfile: ...  # 拒绝时抛 StartupStorageError(state, stage, inspection)
```

`quantide.app` 在导入页面模块和 `create_app` 之前调用该守卫；`create_app` 自己再调用一次，供直接嵌入的调用方使用。对已打开数据库的同进程复用，使用 `inspect_open_startup_profile(connection, config_home, db_path=...)`：先核对 live connection 的 `main` 数据库就是启动路径，再验证历史、校验和、冻结 v1 结构与两份清单配对，必须得到真实 `CURRENT`；不得只按路径或 `db.init`/`is_ready` 放行。规则：

- 数据库不存在：只有没有 `config_manifest.json`、解析到的数据目录没有 `data_manifest.json`、且 config home 通过与 initializer 相同的只读 freshness 检查时才作为全新候选；config home 只允许不存在或仅含空初始化锁与 `.session-key`/`.session-key.lock`，任何未知内容都直接拒绝。residue 一律 fail-closed，且不创建数据库。真实入口的检查发生在页面模块导入之前，因此拒绝时不会写出 session key。
- 数据库存在：先用 `mode=ro&immutable=1` 只读核对可读性与 v1 版本；失败时不读取 AppState、不打开写连接。
- 数据库可用时，从 `app_state.app_home` 读取已配置数据目录；没有时依次接受同目录 `data_manifest.json` 或显式 `QUANTIDE_DATA_HOME`；都没有则返回 `UNKNOWN`，不得回退默认家目录猜配。
- 最终以 `inspect_production_profile` 为准；只有 `CURRENT` 才继续。
- `CURRENT` 通过 `SQLiteDB.open_existing` 以 `mode=rw` 打开，跳过 `_init_tables`、补列、建表和废弃表清理；打开前文件不存在时拒绝，绝不隐式创建。
- 拒绝发生在写连接、WAL 切换、认证表、任务恢复、扩展加载、单实例检查和后台任务之前。三个 profile 文件、目录内容与 sidecar 不变。
- 全新候选和已存在 profile 都会以零超时试探既有 `quantide.initialize.lock`；被其他进程持有时返回 `LOCKED`，不等待、不抢占、不创建锁文件。
- 空配置目录保留既有全新入口，并在该隔离路径创建同目录 v1 profile；`.session-key`/`.session-key.lock` 视为应用导入期脚手架，不算用户旧数据。数据库已存在但清单缺失的目录不视为全新。
- 同一进程内数据库单例已绑定到该路径时，重复调用 `create_app` 只能通过 live connection 重新验证真实 `CURRENT`（路径、历史、校验和、冻结结构、两份清单配对）；路径相同或调用过 `db.init` 不构成放行证据。

新装向导首次保存数据目录（本轮接入）：

```python
def preflight_data_home(config_home: str | Path, data_home: str | Path) -> None: ...
def pair_new_data_home(
    config_home: str | Path,
    data_home: str | Path,
    *,
    allow_create: bool = True,
) -> PairedDataHome: ...  # 拒绝时抛 DataPairingError(state, stage)
```

`save_runtime_config` 在 `init_completed` 为 false 的首次保存中，先只读校验 config 清单只读得到 `profile_id`，再在写入探测创建目录之前对目标数据根执行 `preflight_data_home`。目标必须是源码树之外、非符号链接、非嵌套且全新的目录；已带同一 `profile_id` 的严格 v1 `data_manifest.json` 视为幂等重试，即使目录现在已有行情数据也接受且不改写。已有其他 profile 的清单、旧行情目录、未知内容、符号链接、嵌套目录和源码树路径全部拒绝，不删除并发写入的文件。只有配对成功后才以 `dataclasses.replace` 构造新 `AppState` 并持久化 `app_home`；保存失败回滚进程缓存，旧路径不变。配对写入与 `app_state` 保存跨文件、跨 SQLite，不宣称原子；极端情况下可能留下已配对清单但状态未保存，重试会幂等接受该清单。

已完成初始化的 profile 在本轮只允许保存规范化后相同的路径，用于设置页重新保存因子/策略目录或网络参数；不同数据根明确拒绝，不创建清单、不迁移、不删除旧数据。换根迁移、备份/安装器、CLI、健康/版本 payload 仍不在本轮范围。`profile_id` 只配对两份清单，不是 SQLite 自身认证。

只读实现约定：

- 文件数据库使用 `mode=ro&immutable=1`；没有未合并 WAL/回滚日志时才读取，避免创建 `-wal`/`-shm` 或 `-journal`。
- 已存在未合并 WAL/回滚日志时返回 `UNKNOWN`，不得读取可能过期的快照；零字节主库带非空 sidecar 时同样不得判空。
- 检查函数只读显式路径或既有连接，不创建目录、数据库、manifest、日志或迁移锁，也不调用会补列/建表的 `quantide/data/sqlite.py`。
- manifest 检查只解析版本字段；坏 JSON、缺失字段、非整数版本和顶层非对象均返回 `UNKNOWN`，诊断不回显配置内容或密钥。
- 只有真正以 `sqlite_` 字面前缀开头的对象才视为 SQLite 内部对象，不能用 `LIKE 'sqlite_%'` 误吞 `sqliteX_...` 等用户表。
- `PRAGMA user_version` 高于程序支持版本但没有迁移表时返回 `DATABASE_NEWER`，不得判为 `EMPTY`。
- 迁移行必须使用整数版本和非空文本字段；类型错误或缺失值返回 `VERSION_TABLE_INCONSISTENT`，诊断只给行号，不回显原值。连续性检查随记录数量增长，不按最大版本号分配空间。
- 先校验当前程序已知的已应用迁移 checksum，再判断 `MIGRATION_REQUIRED`；缺少预期校验和时 `checksums_verified=false`，不得声称已校验。

`require_current_profile`（或先调用 `inspect_production_profile` 再判断状态）必须在业务路由、后台任务、因子发现、模型加载和数据同步之前调用。允许状态：

- `CURRENT`：继续启动。
- `MIGRATION_REQUIRED`：停止启动，提示 `millionaire migrate apply`。
- `DATABASE_NEWER`：停止启动，提示安装支持该版本的更新程序或恢复备份。
- `UNVERSIONED_LEGACY`：停止启动，明确“不支持从 v0.5 或更早版本升级”；不提供 adopt，不写入、不删除任何数据，也不当作空环境重新初始化。
- `VERSION_TABLE_INCONSISTENT`：`schema_migrations` 与 `PRAGMA user_version` 不一致，停止启动并报告两边版本。
- `CHECKSUM_MISMATCH`：停止启动，报告迁移名和期望/实际 checksum。
- `EMPTY` / `MISSING`：可作为全新初始化候选，但不得报告为 `CURRENT`。
- `UNKNOWN`：资料不足（部分 profile 文件、未合并 WAL 等），停止启动并要求人工确认。
- `LOCKED`：停止启动，提示另一个迁移进程正在运行。

Web 健康接口新增兼容字段（示意）：

```json
{
  "status": "ok",
  "pid": 12345,
  "edition": "millionaire",
  "readiness": true,
  "business_ready": false,
  "version": {
    "app": "0.6.0",
    "db_schema": 1,
    "config": 1,
    "data_layout": 1,
    "plugin_api": 1,
    "model_format": 1,
    "cli_schema": "1.0",
    "skill": null
  },
  "migration": {
    "state": "CURRENT",
    "pending": []
  }
}
```

字段语义：

- 保留 `status` / `pid` / `edition`。运行时正常且存储就绪为 `200` / `ok`；运行时启动失败为 `503` / `degraded`；运行时正常但存储契约未就绪为 `503` / `blocked`。
- `readiness` 表示 Web 进程与存储契约可用：启动时严格核验的 profile 为 `CURRENT`（全新安装取创建后复查结果）、存储版本匹配本程序、无待执行迁移且运行时引导未失败。它不代表向导或行情数据已完成。
- `business_ready` 单独表示向导和业务是否已完成；首次安装仍为 `false`，但 Web/存储就绪，因此 `readiness` 为 `true`、接口为 `200`，可以进入向导。
- `version` 的 app 与运行时版本取自真实程序，db/config/data 取自已核验 profile，plugin/model/CLI schema 取自本程序；官方 Skill 未随安装包分发时 `skill` 为 `null`，不虚构版本。
- `migration.pending` 只由生产 registry 与已核验数据库版本计算；当前生产 registry 仅 v1，`CURRENT` profile 必为空。测试专用 v1→v2 registry 只用于验证 `MIGRATION_REQUIRED` 映射。
- `migration.state` 只有在 profile 已核验 `CURRENT` 且数据库、config、data 版本都与本程序一致时才为 `CURRENT`；较新的 config/data 分别报告 `CONFIG_NEWER` / `DATA_LAYOUT_NEWER`，较新的数据库报告 `DATABASE_NEWER`。数据库版本低于目标且 registry 中确有对应迁移时才报告 `MIGRATION_REQUIRED`，否则为 `UNKNOWN`，不会凭空造迁移步骤。
- 快照在启动时生成并只读缓存到 `app.state`。健康请求不重新打开活跃 SQLite、不探锁、不生成 sidecar、不执行迁移，也不回显 `startup_error` 原文、路径、`profile_id`、密钥、账户或清单原值。
- 根本拒绝启动的 profile 仍不注册业务路由、不启动服务，也不为 HTTP 健康放开；其诊断走 CLI（`doctor` / `migrate check`）。
- 现有安装器等待脚本与验收脚本默认走严格模式：`readiness` 必须是真布尔 `true`，`migration.state` 必须为 `CURRENT` 且 `pending` 为空，`status=ok`，并核对预期 app/db/config/data 版本、`pid` 与 `edition`；预期版本来自本程序定义或已安装产物，不取自响应。`install.sh` 显式传 `--strict`；非安装旧消费者可显式选择 `--legacy-status-only` 保留仅校验 `status=ok` 的行为，安装验收不会默认绕过版本检查。托盘/菜单存活检查继续使用旧 `pid` 合同（`legacy_health`），不参与安装验收门禁。对已有托管安装，`install.sh` 已接线 `check → 停旧服务 → 备份 → apply → 切换 current → 启动 → 健康检查`：暂存新版后先用暂存版本只读 `migrate check`；`CURRENT` 才继续替换；待迁移（退出码 `3`）才停旧服务、写冷备份并调用同一暂存版本的 `migrate apply --backup-dir`，成功后才切换并启动。回滚 trap 依据实际阶段：`check` 失败只跑过只读检查，绝不碰服务/`current`/重装；`stop` 未确认则保留原样；只有本次确实停过旧服务且未切换 `current` 才重启旧服务，重启失败如实报“无法重启/请手动启动”。apply 回执由随包 `quantide.service.installer_apply_receipt` 严格解析（结构化 JSON、必需字段、状态/退出码/版本/已提交步骤一致性），`migrated` 用暂存运行时、干净回滚用旧运行时只读 `doctor` 复查磁盘版本；空/截断/重复字段/非预期退出不切换、不重启。备份失败非零退出、不切换、不启动；干净回滚（`source_modified=false`）只有在停服锁内用 `verify_migration_backup` 复核本次备份与当前 config/data 根的完整迁移历史/schema/业务摘要完全一致后才重启旧服务，否则标注“恢复未确认”且不重启；部分提交（`source_modified=true`）不切换、不启动任何服务、保持旧服务停止、报告中间版本与备份路径并明确“未尝试数据恢复”；迁移成功但激活失败执行安全回滚：先停止并确认新服务已停，用 `quantide.service.installer_recovery` 把本次已核验备份重建到安装根下的受控新目标（拒绝覆盖、重新验包、真实 `restore` 重建、只读 `doctor` 证明 `CURRENT` 且版本/配对/业务行与备份一致；恢复目标版本取自本次 `migrate apply` 回执的 `from_version`/已核验备份，不硬编码），把 `current` 指回旧运行时并指向恢复出的 profile，旧版本健康通过才报告“已恢复”；已迁移数据库保留为证据、绝不就地覆盖。切换 `current` 或启动旧服务前先用 `quantide.service.installer_registration` 预判该平台的服务注册能否持久化恢复根：Linux systemd 仅保持其持久服务基目录可写，恢复根必须位于该基目录之下，unit 的 `Environment` 逐字写入这两个根（含空格时按单值引号转义），`ReadWritePaths` 同样按单条目序列化（含空格的基目录整体引号化，解析后条目恰为基目录与 `/run/<name>`，绝不拆成 `.../service`、`base` 或扩大到上层/任意根），不放宽全局权限；Windows WinSW 与 systemd 共用同一“服务基目录”契约：`registration_supported` 预检与 `_install_windows` 实际写入的 `millionaire-service.xml` 绑定同一解析结果（含空格与分离根逐字写入），目标不在服务基目录之下时在写配置/调用管理器之前拒绝；无法安全持久化时在写 unit/配置或调用管理器之前拒绝，安装器不切换 `current`、不启动服务、不声称已恢复。macOS launchd 把实际 config/data 根写入作业，可持久化任意可读位置。新服务停不下来、备份无法重建、注册不可持久化或旧健康不通过时不报告已恢复、保留证据并停服（按实际情况说明 `current` 是否已指回旧版本），要求先把备份恢复到全新目录。就地恢复既有 profile 仍未实现，安装器不宣称“未切换”等于“已恢复”，也不把受控重建目标等同于已重新激活的旧服务。

## 5. 配置 manifest

建议路径：`<config_home>/config_manifest.json`，原子写入：

```json
{
  "config_version": 1,
  "app_version": "0.6.0",
  "updated_at": "2026-11-18T12:00:00+08:00",
  "last_migration": {
    "name": "v1_baseline",
    "checksum": "sha256:...",
    "applied_at": "2026-11-18T12:00:00+08:00"
  },
  "profile_id": "profile-0123456789abcdef0123456789abcdef",
  "stores": [
    {"kind": "database", "path": "quantide.db", "schema_version": 1, "rebuildable": false},
    {"kind": "user_factors", "path": "factors", "schema_version": 1, "rebuildable": false}
  ]
}
```

规则：

- 首次初始化写入；配置迁移成功后原子替换。
- `config_version`、`app_version`、`updated_at`、`last_migration`、`profile_id` 与 `stores` 都是必需字段；`last_migration` 必须引用当前冻结的 v1 基线名称和 checksum。
- `profile_id` 是首次全新初始化时生成一次的随机不透明标识（格式 `profile-` 加 32 位小写十六进制），不含路径、用户名、应用版本或时间戳。config 与 data 清单记录同一个值，完整 profile 入口要求两者存在、格式合法且相等。匹配的整套文件搬到新路径后仍可检查；不得在老库或缺少该字段的既有产物上自动补写。
- `stores` 必须恰好覆盖配置目录的 v1 已知存储（数据库、用户因子/策略/扩展、模型元数据、回测日志、策略报告、可重建样例），路径、schema 版本和 `rebuildable` 分类必须与冻结 v1 事实一致；未知 `kind` 或与已知事实路径冲突的条目一律拒绝，避免清单条目被用来忽略或删除事实文件。上例为字段形状节选，实际集合以 `quantide.migrations.CONFIG_STORES` 为准。
- 未知顶层字段保留并在诊断中告警，不得静默删除。
- manifest 不包含密钥、token、密码、session key。
- 配置文件与 SQLite 数据库的迁移必须在同一升级事务编排中；无法原子保证时，先备份并允许从该备份恢复。

## 6. 数据 layout manifest

建议路径：`<data_home>/data_manifest.json`：

```json
{
  "data_layout_version": 1,
  "app_version": "0.6.0",
  "updated_at": "2026-11-18T12:00:00+08:00",
  "profile_id": "profile-0123456789abcdef0123456789abcdef",
  "stores": [
    {"kind": "daily_bars", "path": "data/bars/daily", "schema_version": 1, "rebuildable": false},
    {"kind": "minute_bars", "path": "data/bars/minute30", "schema_version": 1, "rebuildable": false}
  ]
}
```

规则：

- `data_layout_version`、`app_version`、`updated_at`、`profile_id` 与 `stores` 都是必需字段；缺少任一关键字段即 fail-closed，不自动补写。
- `profile_id` 必须与同 profile 的配置清单完全一致。单份清单原语可以独立生成带各自随机标识的产物，但完整入口不能仅凭两个单文件都合法就返回 `CURRENT`；它要求两份清单显式配对。
- `stores` 必须恰好覆盖 `quantide.migrations.DATA_STORES` 中声明的真实行情路径（日线、30 分钟线、指数、指数权重、涨跌停价、复权因子、证券历史、交易日历、证券列表、每日指标、PIT 状态等）。上例只示意字段形状。
- v1 中行情原始数据与 PIT 输入都是事实数据，`rebuildable=false`；v1 未在 `data_home` 下声明可重建缓存。`rebuildable=false` 的事实数据只能通过显式备份/迁移处理；`rebuildable=true` 的缓存可以清空/重建，不得把缓存错误标记为事实。
- 未知 `kind` 或与已知事实路径冲突的条目一律拒绝，避免用清单条目授权未来删除或忽略事实文件。
- 布局迁移先写新目录/manifest，再原子切换；失败保留旧 manifest 和旧可读路径。
- v0.6 全新安装写入 v1 manifest；已有数据目录缺少 manifest 或 manifest 与现有内容不匹配时，不得猜测布局或补写，按 `UNKNOWN` / `UNVERSIONED_LEGACY` fail-closed；v0.6 不提供 baseline adoption。

## 7. 备份与恢复布局

建议目录：

```text
backup-root/upgrade-20261118T120000Z-1-to-2/
├── backup_manifest.json
├── config/
│   ├── quantide.db
│   ├── config_manifest.json
│   ├── extensions/
│   └── models/
├── user-files/
│   ├── factors/          # 仅当 factor_dir 在 config 外且被纳入备份
│   └── strategies/       # 仅当 strategy_dir 在 config 外且被纳入备份
└── data_manifest.json
```

`backup_manifest.json` 至少包含：

```json
{
  "backup_version": 1,
  "reason": "upgrade",
  "created_at": "2026-11-18T12:00:00+08:00",
  "app_version": "0.6.0",
  "from": {"db_schema": 1, "config": 1, "data_layout": 1},
  "to": {"db_schema": 2, "config": 2, "data_layout": 1},
  "includes_data": false,
  "files": [
    {"path": "config/quantide.db", "sha256": "...", "bytes": 123456}
  ]
}
```

规则：

- SQLite 使用 `sqlite3.Connection.backup()` 生成一致快照，不直接复制活跃 WAL 数据库。
- 备份目录权限 `0700`，文件 `0600`；恢复前验证 manifest 与 SHA-256。
- `includes_data=false` 时必须明确告诉用户行情数据未包含。
- 必须解析实际 `factor_dir`/`strategy_dir`；外部用户目录默认纳入备份，若因体积/权限未纳入，manifest 必须显式列出 `excluded_user_dirs` 和原因，不能静默遗漏。
- 恢复只能作用于停止的服务；恢复后先跑 `doctor`，通过后再启动。

当前实现范围（2026-12-03）：`quantide.migrations.backup.snapshot_stopped_database` 与 `quantide.migrations.backup_manifest` 提供停服单库快照及配套清单，不覆盖完整备份。快照要求来源为仓外、已停止、无任何 `-wal`/`-shm`/`-journal` sidecar 且通过生产 v1 checksum 与冻结结构校验；用 SQLite backup API 写入同目录受控暂存文件，重新校验版本/结构与表集合后再以硬链接原子不覆盖发布，POSIX 文件权限 `0600`。目标必须新建、父目录已存在且不在源码树（含 symlink 别名）；已有目标、错误/未版本化来源、注入失败均 fail-closed 且不留下最终产物或修改他人文件。清单固定声明 `config/quantide.db`、已验证的 db_schema、UTC 时间、用途与单库范围、实际字节数和 SHA-256，并显式写入 `complete_backup=false` 与 `includes` 中 config/data/user_files 为 false；只在快照复验通过后以私有暂存原子不覆盖发布，POSIX `0600`。只读校验重新哈希并检查真实 SQLite 版本/结构、拒绝缺件、篡改、坏 JSON、超前版本、非法/重复/越界路径和 symlink，且不修改任何文件。该组合不包含配置、完整行情、因子、策略、模型或外部用户目录，不支持联机/WAL 源，不提供 CLI、`restore`、`apply` 或安装器接线；不得把它描述成完整可恢复备份，也不得让完整 profile 恢复或 `apply` 接受它为合格备份。

`quantide.migrations.profile_backup` 在同一子集上再前进一步：`create_profile_backup(config_home, data_home, destination, reason=...)` 接受显式、仓外、已停止且通过完整 `inspect_production_profile` 配对/checksum 校验的 v1 两处根，向一次独占新建的仓外目标写入恰好三个冻结文件 `config/quantide.db`、`config/config_manifest.json`、`data_manifest.json`。数据库复用冷快照原语，两份清单保留原字节；目标不得已存在、不得与任一来源根相等/互相包含、不得是源码树或其 symlink 别名。文件用私有暂存 + `os.link` 原子不覆盖发布，逐文件重读实际字节与 SHA-256 后再次用完整 profile 检查确认备份内配对与版本，完成清单最后发布；失败只删除本次按 dev+inode（快照额外核对 SHA-256）证明创建的文件，不删除/覆盖他人文件、不 checkpoint 来源。清单声明 `scope=profile_core`、`complete_backup=false`、`restore_ready=false`、三处版本，`includes` 仅 database/config_manifest/data_manifest 为 true，config_files/market_data/user_files 为 false。`verify_profile_backup` 只读复验字段/布尔类型、固定路径与角色、实际大小/SHA-256、真实 SQLite v1 结构与清单配对，拒绝缺件、篡改、坏 JSON、越界/绝对路径与 symlink。该目录仍不包含配置 JSON、行情、因子、策略、扩展、模型或外部用户文件，不是完整可恢复备份，不得被 `restore`/`apply` 或安装器当作合格备份；CLI、恢复、迁移应用与安装器接线仍未提供。

`quantide.migrations.backup_inventory` 为后续完整备份提供**只读文件清单计划**（`plan_profile_inventory(config_home, data_home)`），本片不复制任何文件。它复用上述停服/配对/校验入口，并从该 profile 的 `app_state` 只读取得实际 `factor_dir`/`strategy_dir`：空值解析为该 config home 下的 `factors`/`strategies`，外部绝对目录按同一 profile 生效，绝不读取当前进程全局 settings、环境或默认家目录。默认工作目录缺失视为可选且允许；一旦存在则必须是普通目录，普通文件、损坏/循环 symlink、不可读、`~` 账户无法解析、相对路径、与 profile 根重叠、路径含 NUL 等非法字节、或任一用户可控祖先组件为 symlink 都记受控 `unresolved`（NUL 记 `unsafe_path`、祖先链接记 `symlink`；根级平台别名仅限实际系统路径 `/tmp`/`/var`/`/etc`/`/home` 作为祖先，更深用户 symlink 与最终组件链接一律拒绝；`..` 在逐段检查后才归一）。显式配置路径中缺失的中间前缀、非目录前缀或其他不可达前缀立即记 `unreachable_prefix` 的受控 `unresolved`，不继续 canonicalize 到其他目录；缺失的最终组件记 `missing_configured_directory`，与未配置时可选默认目录缺失仍允许区分。任何 allowed canonicalisation 都不会把原本不可遍历的路径变成有效，也不会跳过后续用户链接检查；正确 canonical 的外部目录仍可计划，且不裸抛、不回显源路径或配置原值。计划按稳定、去重的备份相对布局列出核心三文件、已知 config-home 事实（`extensions`、`providers`、`models`、`backtest_logs`、`audit-reports`、`factor-tracking`、`strategy_runtimes.json`、`consistency_report.json`、`wind-tunnel-records.json`、`backtest-audit-bindings.json`、`monthly-intents.json`）和外部因子/策略目录。遍历只读取普通文件：FIFO/socket/设备等特殊文件不打开、不哈希、不无界等待，记 `unresolved`；目录枚举失败（含顶层 config root）也记受控 `unresolved`。排除仅基于 profile 明确证据（`logs`、`samples`/`market-snapshots`、`baostock-budget.json`、`.quantide.pid`、`.session-key`、已知锁文件），不再按 `*.lock`/`*-wal` 等泛后缀全局丢弃；`skill install` 写入的 `config/skill-targets.json`（本机导出目标登记）作为明确的本机目标登记整体排除——不复制、不读取/遍历其中列出的 Agent 路径、不让绝对路径进入清单/摘要，仅在它是普通文件时按 `skill_targets`/`local_target_registry` 排除；同名目录、链接或特殊文件仍记受控 `unresolved`，不按泛后缀或外部同名文件误排除；用户树中的 `requirements.lock` 照常纳入，名字像 sidecar 但无法证明可丢的文件记 `possible_sqlite_sidecar` 的 `unresolved`，确知凭据不读取/不回显。两个外部根互相嵌套（任一方向）时都记 `nested_workspace` 的 `unresolved`，不重复计划同一文件；精确同源仍按角色去重并保留 `duplicate_source` 说明。完整行情目录默认只标注不纳入。显式 `include_data=True` 时另由 `quantide.migrations.market_data_inventory.scan_market_data` 按冻结的 `DATA_STORES` 规划 `data_home/data`：逐项标记 `present`/`missing`/`duplicate`/`unresolved`，同目录 profile 不重复计算核心文件与本地工作区，已知运行期锁排除，会话密钥与 `skill-targets.json` 不打开即排除；符号链接、特殊文件、不可读、未知内容、与 profile 核心/用户资产重叠的 store 一律 `unresolved`，不跟随、不静默丢弃。`BackupInventoryPlan.summary()` 仅输出角色、备份相对路径、原因码、`coverage_complete` 与（显式包含时）store 状态，绝对源路径留在内部对象；末尾 `_require_source_unchanged` 只复核核心三文件，非核心清单只是只读观察，不宣称写入阶段所需的一致性保证；`complete_backup=false`、`restore_ready=false`。计划不是备份：不发布清单、不写文件、不提供 CLI/`restore`/`apply`/安装器接线。

`quantide.migrations.user_staging` 在相同入口上做**非核心用户文件受控暂存**（`stage_user_files(config_home, data_home, destination)`），不发布完整清单。它重新生成可信 inventory（不接受调用者传入的计划作为读取授权），任何 `unresolved` 都在写入前整体拒绝；通过后只把计划中非核心、覆盖范围内的普通文件（配置事实、本地/外部用户目录）复制到一个全新 `0700` 的仓外私有目录，核心三文件/行情/缓存/日志/密钥/锁/sidecar 均不复制，既有冷快照与 `profile_core` 合同不变。目标必须独占新建、绝对、无 `..`、在源码树之外且不与 config/data/用户工作区相等或互相包含；相对路径逐段校验空段、`.`/`..`、反斜杠、盘符、NUL、Windows 设备名/非法字符/尾部点空格（用 `ntpath.isreserved`，含 `COM¹`/`LPT²` 与扩展名包裹的保留名）与大小写/文件-目录冲突，宁拒绝不误写。复制以 `O_NOFOLLOW` 读源、`O_EXCL` 建目标（平台有 `O_BINARY` 时一并请求），流式写入并算 SHA-256；来源以实际打开描述符取得的 dev/inode/size/mtime 绑定计划。目标从记录的根到叶逐段核对目录类型 + dev/inode，任一祖先缺失/链接/身份不符即停止，写入、重读与清理都不沿失去归属的路径访问后代。来源复核通过后、返回成功前再做目标树终检：只沿已验证归属的目录扫描，目标目录/文件集合须与本轮应创建者精确相符，每个期望文件须以实际打开 fd 的归属、字节数与 SHA-256 匹配；计划外项只拒绝、不读取内容也不删除。任一变即失败；根或中间目录被替换后不再按旧路径写入或删除。失败只清理本次祖先链可证明归属的文件与目录，不碰源/既有/并发文件，也不留下可误认成完整备份的清单。共享 workspace 去重只暂存一次；任何被省略的空目录（含空树根）都以限制返回，不视为恢复已就绪；不宣称联机/对抗并发替换的原子快照、终检之后的外部变更或 Windows 原生验证。公开 `summary()` 只含角色、备份相对路径、字节/摘要、受控排除与限制，不回显绝对源路径或文件内容；`complete_backup=false`、`restore_ready=false`。

`quantide.migrations.backup_bundle` 在两者之上组装**候选 profile 包**（`create_profile_bundle(config_home, data_home, destination, reason=...)`），scope 为 `profile_bundle_candidate`，仍固定 `complete_backup=false`、`restore_ready=false`。入口自行重新生成可信 inventory，绝不把调用者提供的两个子目录或摘要拼成已授权备份：先在全新独占目标建 `profile_core/` 子目录并调用 `create_profile_backup`（SQLite backup-API 一致快照 + 两份原字节清单 + 内部 `backup_manifest.json`），再在 `user_files/` 调用受控暂存；两阶段前后都重新生成 inventory 并要求 `config_home`/`data_home`/`workspace_roots`/items/exclusions 完全一致且覆盖完整，随后核对核心清单与来源清单同源（manifest 原字节哈希一致）、暂存文件集合与计划一致，源在两阶段间变化即失败、不发布清单。目标从首次写入即须独占新建、绝对、无 `..`、在源码树外且不与来源/工作区相等或互相包含；已存在目标零写入拒绝。写入、重读与清理沿用暂存模块从记录根到叶逐段核对类型 + dev/inode 的归属链，最终 `bundle_manifest.json` 只在所有部件验证通过后独占发布；失败只清理本次祖先链可证明归属的产物，保留外来/替换内容，绝不留可被误认成成功的清单。数据库项记录的是 SQLite 快照哈希，明确区别于来源库原字节。`verify_profile_bundle(bundle_root)` 只接收包根、离线可用（原 profile 路径失效仍可验）：重放 `verify_profile_backup(profile_core)`（含 SQLite 完整性与清单配对）、校验包级清单字段/布尔/版本/scope、`profile_core/` 与 `user_files/` 双方精确文件集合、每条角色/来源/字节/SHA-256、包相对路径无越界/绝对/链接，拒绝缺件、多件、跨目录声明、错误字段/哈希、篡改；在读任何声明文件内容之前，先复用 writer 的同一套可移植路径规则（空/`.`/`..` 段、绝对/盘符、反斜线、`<>:"|?*`、控制字符、设备保留名含上标/包裹形式、尾点/尾空格、大小写与目录前缀/文件-目录别名），拒绝 writer 不可能发出的用户路径，判定不依赖当前主机文件系统是否恰好允许该名字；诊断不回显绝对源路径、秘密或用户数据。包级清单未签名，不能认证恶意整体重制，只能发现不一致；默认不含行情、空目录与共享角色映射限制照旧记录。`skill install` 写入的 `config/skill-targets.json` 作为本机目标登记被整体排除（不复制、不读取/遍历其列出的 Agent 路径、绝对路径不入清单/摘要），因此候选包不携带导出目标位置；恢复后需由 `skill install` 重新注册本机导出根，本片不提供恢复或自动重登记。恢复演练与配置重定位/共享工作区恢复语义另片验收，本片不接生产命令/恢复/apply/安装器。

`quantide.migrations.restore_drill.restore_candidate_bundle(bundle_root, sandbox)` 是**内部恢复演练**入口，不是生产 `restore`/`apply`：只接受 `verify_profile_bundle` 已严格校验的停服候选包与一个显式、仓外、全新的私有沙箱。它按候选包声明的 profile 根布局在沙箱内新建单一 `profile/` 根（同目录）或 `config/`、`data/` 两个根（分离）及工作区，复制 core 的 SQLite 快照与两份原始配对清单，并按受控角色/布局把非核心用户事实映射进沙箱；只在恢复出来的数据库里重定位配置行，不按快照里的绝对路径写回原处或探测真实用户目录，也不修改候选包。候选包格式版本 3 为每个工作区携带一个受控、无原机路径的布局事实（隐式默认/显式本地默认/显式外部/共享归属），并携带受控的 profile 根布局事实（same_directory/separate），均由写入端从已检查的实际 profile 计划产生；更早或缺少这些事实的包在清单阶段拒绝而不是猜测。`verify_profile_bundle` 在严格校验 core/快照哈希与结构后，只读从包内已验证快照取 `factor_dir`/`strategy_dir`（不访问旧主机），用与恢复相同的纯规则把该事实与设置的空/非空或相等、活跃与留存角色、共享排除/限制统一交叉校验；仅改包级 JSON 的恶意重标在验包阶段即拒绝且错误不泄露路径；但仅凭非空历史字符串无法证明“无其他证据的空 local/external”之间的恶意重标，本原语不作此承诺。恢复复用同一规则：空值只匹配隐式默认并保留为空、使用沙箱 `config/<name>` 隐式默认根（活跃文件为 base role）；显式本地默认指向沙箱 `config/<name>`；显式外部指向沙箱 `<name>` 独立根，即使外部根本身是空的也重建该有效根，同名本地 `_local` 文件作为留存副本保留；角色/路径自相矛盾、事实缺失或与存储值/布局冲突时受控拒绝，不凭目录后缀或旧绝对路径猜测。无签名包不证明历史主机状态，本入口只重建有效工作区根，不声称保留所有嵌套空目录或其元数据。`app_home` 非空时重定位到沙箱 data 根；同目录恢复的 data 根与 config 根相同，空 `app_home` 由该根内的 data 清单定位，启动守卫/doctor 必须解析到沙箱而不是默认行情目录。完成后用 `require_current_profile` 严格检查实际沙箱目标为 `CURRENT`，核对 `profile_id` 配对保留，并回读恢复数据库的实际设置、从这些有效目录核验业务文件（而非只检查沙箱存在同名字节）。首片支持分离 profile 与可离线证实的共享外部工作区：共享恢复只在候选包带受控去重证据（共享限制 + `user-files/strategies` 的 `duplicate_source` 排除）、factor 为保留方、两项存储设置非空且字面相等时进行，重建一个沙箱 `factors` 活跃根并把两项设置指向它；反向也要求互证：已核验 SQLite 中两项非空且字面相等时必须同时存在共享声明，否则受控拒绝，避免自洽但冲突的清单把本地留存副本变成活跃策略。同名 `_local` 留存副本各自保留在 `config/factors`/`config/strategies` 且不挤占活跃目录；空共享根重建一个空活跃根；两项都空仍按两个隐式默认处理；不同原始字符串不当作等价平台别名，证据冲突或无法证实的工作区/重复角色映射受控拒绝。已知空目录限制明确保留；沙箱路径在首次写入前按字面检查绝对、无 `..`、父链无用户创建的 symlink（仅允许既有受信平台前缀 `/tmp`/`/var`/`/etc`/`/home` 作为祖先），已存在、与包重叠或位于源码树内一律零写入拒绝。每次打开目标、复核或重定位 SQLite 前都沿本次创建的目录链重新核对类型 + dev/inode，文件身份取自实际创建 fd 而非事后路径认领；SQLite 读写只针对已核验身份的既有库、不静默创建空库。首次写入失败（含 ENOSPC）转为受控错误并只清理本轮可证明归属的产物，中途外来替换/新增内容保留，不删除任何仓外真实文件，也不留就绪标记。`complete_backup` 与 `restore_ready` 仍固定 false；不接生产 CLI/安装器/服务，不恢复行情、会话秘密或 Skill 目标登记。

`quantide.migrations.restore_preflight` 在恢复链上再前进一步：提供**内部、完全无写的恢复预检**，不新增生产 `restore`/`apply` 入口。`plan_restore(bundle_root, config_home=..., data_home=..., workspace_root=..., market_data_home=...)` 与 `plan_rehearsal(bundle_root, sandbox)` 先由 `verify_profile_bundle` 重新校验候选包（不接受调用者传入的清单、摘要、`verified` 或 `restore_ready` 状态），再从已核验内容形成隔离计划：同目录包映射为单一根，且显式 `data_home` 也须通过与 config 相同的字面绝对路径、`..`、
祖先/末端 symlink、源码树/包/行情重叠检查后才判定为同一根；分离包映射为显式 config/data 两个根，外部/共享工作区映射到显式重定位根；计划记录新的 `app_home`/`factor_dir`/`strategy_dir` 值、版本、限制与文件集合，并把显式或配置默认的行情根当作排除守卫，明确 `market_data` 不包含、不写入、不删除。目标根必须是显式绝对路径、无 `..`、仓外、祖先链无用户 symlink；config/data/外部工作区有效根不得互相重叠、不得与候选包或默认行情根重叠。存在内容的目标只做拒绝分类：同 profile、不同 profile、含 `.session-key`、含链接或未知内容分别受控拒绝，绝不报告为可覆盖；活动、初始化、迁移或无法判定的锁状态同样拒绝。计划固定 `complete_backup=false`、`restore_ready=false`、`rehearsal_only=true`、`can_replace_live_profile=false`，失败码稳定为 `bundle_invalid`/`bundle_version`/`invalid_path`/`target_unsafe`/`target_not_directory`/`target_overlaps_bundle`/`root_overlap`/`workspace_root_required`/`workspace_root_unused`/`market_data_invalid`/`target_active`/`target_activity_unknown`/`target_profile_same`/`target_profile_different`/`target_secret_present`/`target_unknown_content`/`target_overlaps_market_data`/`target_exists`/`target_parent_missing` 等。本片仍不实现停服替换、真实恢复、失败注入、CLI 或安装器接线；`plan_rehearsal` 仅镜像既有 `restore_candidate_bundle` 沙箱布局，实际执行仍复用该演练入口。

`quantide.migrations.rehearsal_cutover` 是**仅演练用**的选择切换原语，不是生产 `restore`/`apply`，也不接触安装器 `current`、服务入口或任何既有 profile。`create_rehearsal_root(parent)` 在显式仓外、祖先链无用户链接的既有父目录下新建唯一私有根，在 `mkdir` 后记录根目录与规范祖先的 `(st_dev, st_ino)`/规范路径，并只在进程内签发表登记随机 `token`；owner JSON 只是次级回执，整树复制、替换根、祖先链接或手工句柄都因未获本进程签发而拒绝（`root_replaced`），创建失败只清理能证明为本次创建且仍空、inode 未变的目录，不按名字删除 owner 或外来文件。`restore_rehearsal_slot(rehearsal, name, bundle_root)` 先用已验证 `plan_rehearsal` 的布局事实在**恢复写入前**拒绝分离布局（`layout_unsupported`）与外部/共享工作区（`workspace_unsupported`），通过后交给恢复drill 的私有 `_restore_with_ownership` 恢复到根内新槽位（仅同目录、隐式/本地工作区）；公开 `restore_candidate_bundle` 签名与返回值保持不变，内部入口由恢复写入方自己的 `_Created` 账本返回私有回执 `RestoreOwnership`（槽位根、内部 profile 根、各自 `(st_dev, st_ino)` 与既有目录链）。写槽位自有 `.slot.json` 前先核对真实回执，发布后再复核，全部通过并核验内容后才于**进程内槽位签发表**登记 `(token, name) -> (槽位目录身份, profile 目录身份)`；回执与目标不符或目录在交接点被替换时不写外来回执、不签发；槽位名限制为根内单段 `[a-z][a-z0-9-]{0,31}`，`..`、越界、已存在槽位和外来目录一律拒绝。`select_rehearsal_slot` 在打开槽位内 SQLite/清单之前先要求目标槽位已在本进程签发且槽位目录/内部 profile 目录身份未变（未签发 `slot_unissued`，同名复制/替换 `slot_replaced`，均不改旧标记、不删数据），读取内容后再查一次身份，再在根内协作独占内核锁（`.cutover.lock`）下读取旧选择、以同目录临时文件 + fsync + 原子 `os.replace` 发布专用 `selection.json`（scope/version/owner/slot/profile_id），再重读标记并比较目标实际 SQLite `orders` 业务行；原子发布由实际临时描述符 `fstat` 生成 `PublishedReceipt`（`(st_dev, st_ino)` + 写入字节），switch 校验与回滚只认该回执：重开标记必须仍是同一普通 inode 且字节完全一致，否则 `marker_replaced` 拒绝回滚（同字节新 inode、复制 JSON、事后 lstat 都不算所有权），`os.replace` 后目录 fsync 失败时回执仍由 `MarkerUnconfirmed` 保留；`os.replace` 之前失败报 `marker_write_failed` 并保留旧标记；`os.replace` 成功后的目录 fsync 失败或切换后校验失败，在同一协作锁内对有已验旧选择者执行同进程回滚：回滚后用 `_read_selection` 重读旧槽名、旧 `profile_id` 与旧 SQLite `orders` 行，只有全部一致才报 `switch_rolled_back` / `recovery=confirmed`；回滚标记已替换但 fsync 未确认报 `rollback_durability_unconfirmed`，回滚发布失败报 `rollback_failed`，回滚后重读不一致报 `rollback_uncertain`，无已验旧选择、外来标记、被替换根/槽位或旧目标不可验（含业务行已变）报 `rollback_refused`。回滚在旧槽核验及临时回滚文件写/fsync 之后、原子 `os.replace` 之前再做一次最终检查：根归属与本次预期标记回执必须仍成立；失败则不 replace，只删除有凭据的本次临时文件，保留原槽、被移走标记与外来字节，报告 `rollback_refused`/`actual_slot=unknown`，不宣称已回滚。这是最后一次检查，不是原子 compare-and-swap，也不构成任意并发防护。所有结果都带失败后实际标记读取 `actual_slot`：该读取只使用仍有根归属、仍是回执对应有界普通文件且契约完整的受控标记，根被换、链接/特殊文件、外来内容或任一疑点都返回 `unknown`，不跟随链接、不无界读取、不回显非法 slot 字符串；不据异常名推断；回滚整段重读虽已确认旧选择但该独立原始读取若不一致，则降级 `rollback_uncertain` 而非宣称确认恢复；拒绝回滚时保留现场、不覆盖外来内容、不宣称恢复成功；锁均可重获，成功只可能指向本进程签发且完整校验的槽位。`read_rehearsal_selection` 对标记和槽位做同样的归属、`CURRENT`、`profile_id` 与业务行校验。本片只验证成功、replace 前后故障、同进程故障回滚（confirmed/durability_unconfirmed/failed/uncertain/refused）与发布标记身份回执（同字节新 inode 拒绝、诊断读取隔离）、外部锁、整树复制/伪造句柄/替换根/祖先链接、复制槽位到另一槽名/同名替换/内部 profile 被换/恢复交接点同字节新 inode 替换/回执发布后未签发、真实空/非空外部与分离/共享布局前置拒绝、合法同目录本地布局、跨进程崩溃后标记完好/锁可重获与切回旧槽；不实现生产替换、多根/分离布局、外部/共享工作区切换或进程被杀后的恢复；同进程回滚不声称可跨进程或崩溃后重建，进程内槽位签发不声称可在崩溃/新进程后重建，候选两个标志仍为 false。

`quantide.migrations.rehearsal_crash_assessment.assess_crashed_cutover(root)` 是**仅演练、无凭据、只读**的崩溃后判定原语，不是自动恢复或切回。它先验证字面根路径与祖先链：根必须是绝对、非 `..`、真实目录，本身不能是符号链接；祖先只允许平台别名（`/tmp`、`/var` 等）为链接。根/祖先为用户链接时返回受控 `marker_state=unread`，不读取链接目标的 marker、槽位、订单、锁或阶段记录，也不探锁，明确报 `root_is_symlink`/`root_ancestor_symlink` 与 `assessment_never_reads_through_links`；真实演练根与复制来的真实目录仍可观察。它随后读取标记形态（`absent`/`foreign`/`valid`）、标记指向的 slot/profile、每个槽位 `.slot.json`、`CURRENT` 校验与真实 `orders` 行、协作锁是否可重获、遗留 `.selection.json.*.tmp`，以及可选阶段记录；槽位 `profile_id` 取自严格核验且配对的真实 config/data 清单（`profile.paired_profile_id`），`.slot.json` 的 ID 仅作为 `metadata_profile_id` 报告；元数据与真实清单不一致时报 `slot_metadata_profile_mismatch:<slot>`，marker 的 ID 与真实槽位 ID 不一致时报 `marker_profile_mismatch`，不把可复制副本 ID 当事实。固定返回 `verdict=needs_review`、`authorizes_switch=false`，即使标记可读、所有槽位 `CURRENT`、锁已释放也不宣称恢复。它不创建、不覆盖、不删除任何文件；外来标记/slot 链接只报告不清理；已持有的锁报告不可重获但不 unlink；owner JSON、`.slot.json` 或整树复制都不能重建进程内根/槽位凭据，新进程据此选择被拒 `root_replaced`。`quantide.migrations.rehearsal_stage` 提供最小的演练专用阶段记录原语（`before_replace`/`after_replace`，同目录临时文件 + 文件 fsync + 原子替换 + 目录 fsync），但记录是**可复制的诊断证据**，不是凭据、不能授权切换，也不声称证明断电语义；判定只把它作为诊断事实报告。本片用两个真实子进程分别在“临时文件已写、replace 前”和“replace 成功、目录 fsync 前”退出，验证新进程只得到 `needs_review`：前者旧标记与旧槽数据不变并留下可报告的临时文件，后者新标记虽可读但不被视为持久证据，两者锁均可重获、两个槽位真实业务行完整。

## 8. CLI 契约

新增命令：

```text
millionaire doctor [--json]
millionaire migrate check [--json]
millionaire migrate apply --backup-dir PATH [--json]
millionaire backup [--output PATH] [--include-data] [--json]
millionaire restore --bundle PATH --target PATH [--json]
millionaire skill install [--target PATH] [--json]
```

`doctor` / `migrate check` 额外报告 `skill_version` 与 `SKILL_OUTDATED` 诊断（§10.4）；
`skill install` 契约见 §10.4.3。

当前实现范围（2026-12-04）：`doctor`、`migrate check`、`migrate apply`（CURRENT 只读 no-op；待迁移时经独立备份资格核验 + 停服/迁移锁真实执行）、`backup`（创建/验包/停止探测）、`restore`（候选包恢复到全新空目录）与 `skill install` 已接入。`doctor`/`migrate check`/`backup verify`/`backup activity` 只读；`backup` 创建默认范围候选包，`restore` 只把该候选包重建到一个显式、仓外、尚不存在的空目标。`migrate apply` 的写入链已接通：`--backup-dir` 指向的候选包必须被独立证明属于当前 profile、版本与当前业务状态，且持有停服锁与规范迁移锁后才执行；成功返回 `MIGRATED` 与真实版本/`applied`，失败在首个事务前拒绝或事务回滚。生产 registry 仍只有 v1（无用户注入入口），因此生产 CLI 的 `pending` 必为空；测试侧用 v1→v2 registry 验证真实写入。覆盖既有 profile 的生产恢复/回滚和安装器备份/迁移编排尚未提供。Skill 尚未随安装包分发时 `skill_version` 为 `null`，因此暂不产生 `SKILL_OUTDATED`。

`restore` 当前行为：`--bundle PATH` 只接受 `backup` 发布的候选包，入口先用 `verify_profile_bundle` 全量离线复验（不接受调用者传入清单/摘要/`verified`/`restore_ready`），再以 `restore_preflight.plan_rehearsal` 与既有 drill 的同一套布局/工作区规则规划，最后 `restore_candidate_bundle` 在目标内重建并用生产 inspector 要求 `CURRENT`、`profile_id` 配对一致。`--target PATH` 必须是显式、仓外、父目录已存在且尚不存在的新目录；已存在、源码树内、与候选包或默认行情根重叠、祖先含用户符号链接、同 profile/不同 profile 既有内容、含秘密或未知内容的目标均在首次写入前以退出码 `2` 拒绝且保持原内容不变。候选包损坏、不兼容或布局不受支持以 `4` 拒绝；锁、磁盘或写入失败以 `5` 拒绝。成功只报告恢复出的 config/data home、`profile_id`、文件数、工作区、排除项与限制，并固定 `complete_backup=false`、`restore_ready=false`、`replaced_existing_profile=false`；不覆盖既有 profile、不提供回滚、不恢复默认行情/会话密钥/Skill 目标登记。

`backup` 当前行为：`--output PATH` 必须是显式、仓外、父目录已存在且尚不存在的新目标；缺省时在读取来源前以退出码 `2` 拒绝（`MISSING_OUTPUT`），因为尚无安全默认位置。当前工作目录和系统临时目录不是持久备份位置，不会被当作默认值，也不会自动创建默认目录；拒绝信息给出显式示例（`millionaire backup --output "$HOME/millionaire-backup-<日期>"`）并说明目标不含 `..`、不经过用户创建的符号链接、不与 profile/用户工作区/源码树重叠。`--include-data` 未实现，命令在任何写入前以退出码 `2` 拒绝，不会接受后静默漏掉行情。创建前只读探测运行中服务实例锁、初始化锁与迁移锁，随后以零等待持有该 profile 的初始化锁，因此备份期间新启动的服务会被启动守卫拒绝；缺失锁文件不创建，已有锁文件字节不变，安装的 `filelock` 会在释放时删除初始化锁时命令创建并删除同名空脚手架，保持源目录字节一致。成功只在创建后独立只读验包通过时报告，JSON 固定 `scope=profile_bundle_candidate`、`complete_backup=false`、`restore_ready=false`，并列出排除项与限制；候选包可被 `migrate apply` 用作迁前备份，但必须再通过独立的 profile/版本/业务状态资格核验，安装器完整备份编排仍未提供。`backup verify --bundle PATH` 仅凭包根离线复验（原 profile 移走后仍可用），`backup activity` 只读报告停止判定。退出码沿用 §8：`0` 成功/通过，`2` 请求或目标不合法、无可用 profile，`4` 来源不兼容/损坏或候选包无法验证，`5` 锁、磁盘或写入失败。

`migrate apply` 当前行为：接受 `--backup-dir PATH` 与 `--json`。`CURRENT` profile 是真实 no-op：`ok=true`、`status=CURRENT`、`exit_code=0`、`pending=[]`、`from_version==to_version`、`applied=[]`、`source_modified=false`，源文件字节不变且不创建备份目录。仍有待迁移步骤时**不会**把 `migrate check` 当作 apply 成功：缺 `--backup-dir` 返回 `2`（`MISSING_BACKUP_DIR`）零写入；给出路径时先做独立备份资格核验，通过后持停服锁与规范迁移锁真实执行。资格核验复用 `verify_profile_bundle` 的字节校验，再逐项证明：核心三文件（`database`/`config_manifest`/`data_manifest`）齐全、配置与数据清单与当前 profile 逐字节一致、快照的 `user_version`/完整迁移历史（含 `applied_at`、`app_version`）/业务行摘要与当前源一致、快照逻辑结构（表/索引/视图/触发器，取自 `sqlite_master` DDL）与当前源**集合等价**、声明 `db_schema` 等于计划当前版本——**不以包版本、`profile_core` 存在、路径或布尔标志单独授权**。行摘要对每个值使用带类型标记 + 8 字节长度的自定界编码，避免文本含分隔符或“一列拼接”与“多列”碰撞。备份后源新增/移除/修改任一用户表、索引、视图或触发器，或改动迁移历史元数据，均使逻辑结构或历史不再等价，在首个事务前以 `BACKUP_SCHEMA_MISMATCH`/`BACKUP_SOURCE_MISMATCH` 拒绝且不改源（不再接受“源多出对象仍属子集”）。成功后返回 `status=MIGRATED`、真实 `from_version`/`to_version`、`applied` 名单、`backup_verified=true`、`source_modified=true`、`lock_acquired=true`，并按写后实际状态重算 `pending`/`diagnostics` 与文本（剩余步骤如实列出，全部完成才显示无待执行）。每个迁移一步一事务：若 v2 已提交、v3 verify 失败，真实库停在 v2，响应据实报告 `from_version=1`、`to_version=2`、`applied=[v2]`、`source_modified/backup_verified/lock_acquired=true`、`rolled_back=true`、`failed_stage=verify`，`pending` 只剩失败步骤，并在文本注明“仅失败步骤回滚”；绝不谎报未改动或已到目标版本，安装器不得据此切换。缺包/包损坏/跨 profile/业务状态陈旧分别返回 `2`/`4`（`BUNDLE_NOT_FOUND`/`BACKUP_INVALID`/`BACKUP_PROFILE_MISMATCH`/`BACKUP_SOURCE_MISMATCH`），持锁返回 `5`（`LOCKED`），全部在首个事务前拒绝且不改源。资格核验在迁移锁内通过 `apply_migrations(pre_write=...)` 复核，消除核验与写入之间的窗口。生产 registry 仍只有 v1，CLI 不暴露 registry 注入；测试侧通过同一服务函数传入 v1→v2 registry 验证真实写入。

建议 JSON：

```json
{
  "schema_version": "1.0",
  "command": "migrate.check",
  "ok": false,
  "status": "MIGRATION_REQUIRED",
  "exit_code": 3,
  "data": {
    "app_version": "0.6.0",
    "db_schema": 1,
    "target_db_schema": 2,
    "config": 1,
    "data_layout": 1,
    "pending": [
      {"version": 2, "name": "add_order_status", "checksum": "sha256:..."}
    ],
    "backup_required": true
  },
  "diagnostics": []
}
```

稳定退出码建议：

| 退出码 | 含义 |
| --- | --- |
| `0` | 已是最新 / 操作成功 |
| `2` | 参数、配置或请求不合法 |
| `3` | 需要迁移（`MIGRATION_REQUIRED`） |
| `4` | 不兼容（`DATABASE_NEWER` / `CONFIG_NEWER` / `DATA_LAYOUT_NEWER` / `CHECKSUM_MISMATCH` / `UNVERSIONED_LEGACY` / `VERSION_TABLE_INCONSISTENT` / `UNKNOWN`） |
| `5` | 锁、备份、磁盘或迁移执行失败 |

`migrate apply` 成功时返回 `status=MIGRATED`、真实 `from_version`/`to_version`、`applied` 名单、`backup_dir`、`backup_verified=true`、`source_modified=true`、`lock_acquired=true`；失败时保留稳定失败码、阶段、数据库是否回滚与备份路径，且不改源。

## 9. 安装器升级契约

macOS `scripts/packaging/install.sh` 的升级顺序必须调整为：

```text
1. 校验/解压新版到 versions/<version>.<suffix>/
2. <staged-runtime> -m quantide.cli migrate check --json
3. 停止旧服务
4. 获取 migration.lock
5. <staged-runtime> -m quantide.cli backup --output <backup-root>
6. <staged-runtime> -m quantide.cli migrate apply --backup-dir <backup-root>
7. 原子切换 current -> staged
8. 启动新服务
9. wait-for-service 校验 health.version / migration.state
10. 成功：保留旧版本与备份；失败：停止新服务、恢复备份、切回旧版本、启动旧服务

官方 Agent Skill 随版本目录内嵌（`<install_root>/skills/`），切换 `current` 后
新版本目录内的技能随之生效；不得在升级脚本里改写用户通过 `millionaire skill install`
挂载到 `.github/skills/`、`~/.claude/skills/`、`~/.config/opencode/skills/` 的副本，
只在步骤 9 之后由 `doctor` 提示 `SKILL_OUTDATED` 与重新导出命令。
```

约束：

- 迁移必须在切换 `current` 之前完成。
- 迁移检查、备份、apply 只能调用安装包自带运行时，不能依赖用户 Python 环境。
- 旧程序目录在成功升级后至少保留一个版本，便于人工恢复；清理策略另行定义。
- Linux/Windows 安装器必须复用同一个 `migrate`/`backup` CLI，不得各自实现 SQL。

## 10. 插件与模型兼容

### 10.1 外部因子插件

`FactorPlugin` 增加可选字段：

```python
api_version: int = 1
```

加载规则：

- 缺省视为 1，兼容 v0.6 及后续插件；不强制用户改文件。
- `api_version > PLUGIN_API_VERSION` → `INCOMPATIBLE`，跳过该插件并给出结构化诊断。
- 不兼容插件不得阻止内置因子、其他插件或服务启动。
- 系统不得自动改写插件源码。

### 10.2 用户策略

建议 `BaseStrategy` 暴露：

```python
API_VERSION = 1
```

发现时只做兼容校验；不在本规格内实现策略源码迁移。

### 10.3 模型

模型 metadata 增加：

```json
{
  "model_format_version": 1
}
```

不兼容模型必须被拒绝加载，不能静默用当前解释器反序列化后继续运行。

## 10.4 官方 Agent Skill（`SKILL.md`）

官方技能包位于 `millionaire-factor-mining/SKILL.md`，仓库内 `skills/` 与 `.github/skills/`
两份内容必须完全一致；发布构建以 `skills/` 为准并校验 `.github/skills/` 一致。

### 10.4.1 版本事实

技能包 frontmatter（YAML）：

```yaml
---
name: millionaire-factor-mining
skill_version: 0.6.0          # 必须等于本次发布的 app_version
plugin_api_version: 1         # 该技能所描述/依赖的插件契约版本
---
```

- `VersionInfo.skill_version: str | None` 取自已安装技能的 frontmatter；未安装技能时为
  `None`。`storage_versions.py` 不再维护单独的 `SKILL_VERSION` 常量，避免第二份手写版本。
- 发布构建校验：内嵌技能的 `skill_version` 与本次发布 `app_version` 必须相等。
- 绑定校验：`skill_version` 与 `app_version` 必须相等；`plugin_api_version` 必须
  `<=` 当前 `PLUGIN_API_VERSION`，且低于当前值时技能判定为 `SKILL_OUTDATED`
  （技能文档还没跟上新的插件契约）。
- 健康 / `doctor` 输出增加 `skill_version` 字段，信封版本不变。

当前仓库两份 `SKILL.md` 只声明 `name` 与 `description`；实施时按上面的 frontmatter
补齐 `skill_version` 与 `plugin_api_version`，并保持 `skills/` 与 `.github/skills/`
字节一致（比对测试见 test-plan §4）。

### 10.4.2 打包与部署路径

| 分发形态 | 内置位置 | 说明 |
| --- | --- | --- |
| wheel | `quantide/skills/millionaire-factor-mining/SKILL.md`（打包进 `quantide` 包数据） | 只读 |
| macOS 原生包 | `<install_root>/skills/millionaire-factor-mining/SKILL.md` | 与版本目录同级，随 `current` 切换 |
| Linux/Windows | 同上 | 安装器复制，不复制业务逻辑 |

约束：

- 内置技能为只读资源；运行期不得改写，升级只能随 `current` 原子切换更新。
- 卸载与回滚一起带走 `skills/` 目录内嵌部分。

### 10.4.3 CLI 导出

```text
millionaire skill install [--target PATH] [--json]
```

- `--target PATH` 指向 Agent 的技能根目录（其下创建 `millionaire-factor-mining/`），
  例如 `.github/skills`、`~/.claude/skills`、`~/.config/opencode/skills`。
- 省略 `--target` 时导出到当前安装的默认项目级 Skill 目录。
- 只写 `millionaire-factor-mining/` 子目录；目标目录中其它第三方技能不读取、不覆盖、不删除。
- 目标已存在同目录时，比较 frontmatter `skill_version`：相同则 `status=UNCHANGED`；
  不同则原子替换并报 `status=UPDATED` + `previous_skill_version`。
- `--json` 稳定信封（示例）：

```json
{
  "schema_version": "1.0",
  "command": "skill.install",
  "ok": true,
  "status": "UPDATED",
  "exit_code": 0,
  "data": {
    "skill_id": "millionaire-factor-mining",
    "skill_version": "0.6.0",
    "plugin_api_version": 1,
    "previous_skill_version": "0.4.0",
    "target": "/home/u/.claude/skills/millionaire-factor-mining"
  },
  "diagnostics": []
}
```

`status` 取值：`INSTALLED` / `UPDATED` / `UNCHANGED` / `TARGET_UNAVAILABLE`（目录不可写）。失败用退出码 `5`（与 `backup`/迁移执行失败一致），不外抛堆栈。

### 10.4.4 升级识别

`doctor` 与 `migrate check` 扫描已注册的 Skill 根目录（安装包内嵌 + `skill install`
记录的目标路径），对每个 `millionaire-factor-mining` 目录读取 frontmatter：

- `skill_version == current_app_version` 且 `plugin_api_version >= PLUGIN_API_VERSION`：
视为当前版本，无诊断；
- `skill_version` 低于当前，或 `plugin_api_version < PLUGIN_API_VERSION`：
  追加诊断 `{"code": "SKILL_OUTDATED", "skill_id": ..., "found": ..., "expected": ..., "path": ..., "next": "millionaire skill install --target <path>"}`；
- `SKILL_OUTDATED` 为警告：`ok` 不受影响、退出码不变、服务照常启动；
- 非本工具拥有的技能目录（不含 `skill_id` 或 `skill_id` 不匹配）不下结论、不报错；
- 内嵌技能位于 `current` 版本目录内，随切换自然是最新；`SKILL_OUTDATED` 的实际来源是
  用户 `skill install` 到外部 Agent 目录的副本，以及（若实现记录安装清单）legacy 安装目录中的旧副本。

识别结果写入 `doctor --json` 的 `diagnostics`；`skill install` 不读取、不修改它们。

## 11. 迁移作者检查清单

- [ ] 版本号连续且未被其他分支占用。
- [ ] checksum 固定，迁移文件提交后不可修改。
- [ ] 不访问网络、Web、后台任务或真实行情源。
- [ ] DDL/回填/迁移记录在同一事务。
- [ ] 有独立 verify，覆盖行数、约束、空值、类型和外键。
- [ ] 对需要保留的用户事实有备份/恢复测试。
- [ ] 只使用临时目录和 fixture，不写源码 checkout。
- [ ] 失败诊断包含迁移名、阶段、回滚结果、备份路径。
- [ ] 在 v0.6 基线 fixture 和上一发布版 fixture 上验证。
- [ ] 更新发布说明中的版本、耗时、不可逆边界和恢复方式。
