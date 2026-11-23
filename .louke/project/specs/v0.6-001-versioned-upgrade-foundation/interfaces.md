# 版本化升级与存储演进 — 接口契约

- **Spec ID**：`v0.6-001-versioned-upgrade-foundation`
- **状态**：`Draft for review`。模块路径和字段名为建议契约，Review 后可调整；语义不得回退。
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
# 官方 Agent Skill 随包版本；由技能包 frontmatter 声明，发布构建校验：
# skill_version == app_version，且该技能引用的插件契约版本 >= PLUGIN_API_VERSION。
SKILL_VERSION = "0.5.0"


@dataclass(frozen=True)
class VersionInfo:
    app_version: str
    db_schema_version: int
    config_version: int
    data_layout_version: int
    plugin_api_version: int
    model_format_version: int
    cli_schema_version: str
    skill_version: str
```

`skill_version` 与 `plugin_api_version` 的绑定校验见 §10.4。

- `app_version` 必须来自 `quantide.config.branding.get_runtime_version()`，不得再维护第二份手写应用版本。
- v0.5 发布时四个 storage 类版本固定为 `1`。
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
    LOCKED = "LOCKED"
    FAILED = "FAILED"
```

## 4. 启动兼容守卫

建议入口：`quantide/data/schema_guard.py`。

```python
def inspect_schema(connection: sqlite3.Connection) -> SchemaStatus: ...
def require_current_schema(connection: sqlite3.Connection) -> None: ...
```

`require_current_schema` 必须在业务路由、后台任务、因子发现、模型加载和数据同步之前调用。允许状态：

- `CURRENT`：继续启动。
- `MIGRATION_REQUIRED`：停止启动，提示 `millionaire migrate apply`。
- `DATABASE_NEWER`：停止启动，提示安装支持该版本的更新程序或恢复备份。
- `UNVERSIONED_LEGACY`：停止启动；只有显式 `migrate adopt --from v0_5_candidate` 可处理。
- `CHECKSUM_MISMATCH`：停止启动，报告迁移名和期望/实际 checksum。
- `LOCKED`：停止启动，提示另一个迁移进程正在运行。

Web 健康接口新增兼容字段（示意）：

```json
{
  "status": "ok",
  "pid": 12345,
  "edition": "millionaire",
  "readiness": true,
  "version": {
    "app": "0.5.0",
    "db_schema": 1,
    "config": 1,
    "data_layout": 1,
    "plugin_api": 1,
    "model_format": 1,
    "cli_schema": "1.0"
  },
  "migration": {
    "state": "CURRENT",
    "pending": []
  }
}
```

版本不兼容时 `status` 可为 `blocked`，`readiness=false`；不得返回敏感配置。

## 5. 配置 manifest

建议路径：`<config_home>/config_manifest.json`，原子写入：

```json
{
  "config_version": 1,
  "app_version": "0.5.0",
  "updated_at": "2026-11-18T12:00:00+08:00",
  "last_migration": {
    "name": "v1_baseline",
    "checksum": "sha256:...",
    "applied_at": "2026-11-18T12:00:00+08:00"
  }
}
```

规则：

- 首次初始化写入；配置迁移成功后原子替换。
- 未知顶层字段保留并在诊断中告警。
- manifest 不包含密钥、token、密码、session key。
- 配置文件与 SQLite 数据库的迁移必须在同一升级事务编排中；无法原子保证时，先备份并允许从该备份恢复。

## 6. 数据 layout manifest

建议路径：`<data_home>/data_manifest.json`：

```json
{
  "data_layout_version": 1,
  "app_version": "0.5.0",
  "updated_at": "2026-11-18T12:00:00+08:00",
  "stores": [
    {"kind": "daily_bars", "path": "data/bars", "schema_version": 1, "rebuildable": false},
    {"kind": "factor_cache", "path": "cache/factors", "schema_version": 1, "rebuildable": true}
  ]
}
```

规则：

- `rebuildable=false` 的事实数据只能通过显式备份/迁移处理。
- `rebuildable=true` 的缓存可以清空/重建；不得把缓存错误标记为事实。
- 布局迁移先写新目录/manifest，再原子切换；失败保留旧 manifest 和旧可读路径。
- 旧 v0.5 数据没有 manifest 时，只允许由一次性 baseline adoption 写入 v1 manifest；不得猜测任意历史布局。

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
  "app_version": "0.5.0",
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

## 8. CLI 契约

新增命令：

```text
millionaire doctor [--json]
millionaire migrate check [--json]
millionaire migrate apply --backup-dir PATH [--json]
millionaire backup [--output PATH] [--include-data] [--json]
millionaire skill install [--target PATH] [--json]
```

`doctor` / `migrate check` 额外报告 `skill_version` 与 `SKILL_OUTDATED` 诊断（§10.4）；
`skill install` 契约见 §10.4.3。

`migrate apply` 不自行创建备份；`--backup-dir` 必须指向由 `backup` 生成、manifest/hash 已通过校验且覆盖当前版本的备份目录。安装器先调用 `backup`，再以同一路径调用 `apply`。

建议 JSON：

```json
{
  "schema_version": "1.0",
  "command": "migrate.check",
  "ok": false,
  "status": "MIGRATION_REQUIRED",
  "exit_code": 3,
  "data": {
    "app_version": "0.5.0",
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
| `3` | 需要迁移（`MIGRATION_REQUIRED` / `UNVERSIONED_LEGACY` 且可 adoption） |
| `4` | 不兼容（`DATABASE_NEWER` / `CONFIG_NEWER` / `DATA_LAYOUT_NEWER` / `CHECKSUM_MISMATCH` / 不支持的 adoption） |
| `5` | 锁、备份、磁盘或迁移执行失败 |

`migrate apply` 成功时返回最终版本和备份路径；失败时保留失败迁移名、阶段、数据库回滚状态和备份路径。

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

- 缺省视为 1，兼容既有 v0.5 插件；不强制用户改文件。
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
skill_version: 0.5.0          # 必须等于本次发布的 app_version
plugin_api_version: 1         # 该技能所描述/依赖的插件契约版本
---
```

- `VersionInfo.skill_version: str` 取自这里；`storage_versions.py` 的 `SKILL_VERSION`
  以同一字符串为准，二者不一致视为发布构建失败。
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
    "skill_version": "0.5.0",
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
- [ ] 在 v0.5 fixture 和上一发布版 fixture 上验证。
- [ ] 更新发布说明中的版本、耗时、不可逆边界和恢复方式。
