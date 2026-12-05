# 版本化升级与存储演进 — 主规格（Spec）

- **Spec ID**：`v0.6-001-versioned-upgrade-foundation`
- **状态**：`Draft for review`。本文定义待实现合同，不代表功能已交付。
- **创建日期**：2026-11-18
- **关联**：[用户故事](story.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。
- **上游依赖**：`v0.5-001` 的产品边界、路径纪律、质量门禁与原生安装/验收体系。
- **维护者定案（2026-12-03）**：v0.6 是第一个支持版本化升级的正式发行版，升级支持从 v0.6 起算；v0.6 不支持从 v0.5 或任何更早版本升级，不提供 legacy/candidate adoption，不为旧库补写版本，也不生成 v0.5 升级夹具。

## 1. 背景与现状

v0.6 是首个支持版本化升级的正式发行版。自 v0.6 全新安装建立存储 v1 起，以下事实必须持续可读：

- 账户、认证、订单、成交、持仓、组合与审计事实；
- 用户策略、外部因子插件、风险扩展、配置、模型与运行规格；
- 可重建的因子/面板/回测缓存；
- Parquet 行情数据、交易日历、停牌/涨跌停等基础数据。

当前实现只能覆盖有限情况：

- `quantide/data/sqlite.py:224` 的 `_init_tables` 使用 `if_not_exists`，`quantide/data/sqlite.py:243` 只补缺失列和索引；不能改名、改类型、回填、处理约束或配置语义。
- `quantide/data/models/daily_bars.py:77` 与 `quantide/service/model_store.py:147` 是局部特例迁移，不是统一版本链。
- `scripts/packaging/install.sh:44` 的 rollback 只恢复上一程序版本和服务，不恢复被新版修改的数据。
- `scripts/verify_installer.py` 主要重复安装同一产物，不能证明“旧发布版 → 新发布版”。
- `pyproject.toml:5`、`quantide/__init__.py:5` 曾长期停留在 `0.3.1`，与产品/验收使用的 v0.5 标识不一致；本规格实施时已统一为 `0.6.0`，后续发布必须继续保持单一、可核对的运行时版本事实。

因此本规格先建立**版本化存储与升级基础设施**，不新增业务功能。v0.5 及更早版本产生的未版本化数据只做只读识别并明确拒绝，不写入、不删除，也不当作空环境。

## 2. 目标

1. 在 v0.6 正式发布时冻结（全新安装建立 v1 基线）：
   - `db_schema_version = 1`
   - `config_version = 1`
   - `data_layout_version = 1`
   - `plugin_api_version = 1`
   - `model_format_version = 1`
   - 既有 CLI JSON `schema_version = "1.0"`
2. 建立不可变、可校验、可事务执行的前向迁移链。
3. 应用启动只读校验版本，不在既有库上偷偷做未登记的 schema 变更。
4. 升级前生成一致备份；失败可恢复数据与程序；不兼容版本 fail-closed。
5. 配置文件、数据布局、模型和插件 API 都有明确的版本归属。
6. 每个正式发布版本留下可升级 fixture，跨版本门禁成为发布条件。
7. 安装器与 CLI 共享同一套迁移/备份/检查服务，不复制业务逻辑。

## 3. 非目标

- 不实现应用内自动更新、后台抓取新版本、自动重启升级。
- 不实现数据库降级或 reverse migration。
- 不自动改写用户插件/策略源码。
- 不承诺任意第三方修改过的数据库可迁移；只支持本产品从 v0.6 起写入的版本化数据库。
- v0.6 不支持从 v0.5 或任何更早版本升级，不提供 legacy/candidate adoption，也不生成 v0.5 升级夹具。
- 不在本规格内重写全部行情存储层，只建立版本 manifest、迁移入口和兼容规则。
- 不改变 v0.5-001 的功能、实盘隔离、数据目录、安全边界与质量阈值。

## 4. 术语与版本事实

| 名称 | 含义 | 所有者 |
| --- | --- | --- |
| `app_version` | 当前程序版本，来自安装元数据 | `quantide.config.branding.get_runtime_version()` |
| `db_schema_version` | 数据库结构 + 数据语义版本 | `schema_migrations` 最新版本 |
| `config_version` | 配置字段/语义版本 | 配置 manifest |
| `data_layout_version` | 行情目录/Parquet/manifest 布局版本 | 数据 manifest |
| `plugin_api_version` | 外部因子/策略扩展 API 版本 | 插件元数据，缺省为 1 |
| `model_format_version` | 模型持久化格式版本 | 模型 metadata |
| `cli_schema_version` | 结构化 JSON 输出信封版本 | 现有 `"1.0"` |
| `skill_version` | 官方 Agent Skill（`SKILL.md`）随包版本 | 技能包 frontmatter，与 `app_version` 同发布绑定 |

规则：

- 一个发布构建只能声明一个 `db_schema_version`。
- 版本号是单调递增整数；已发布版本的迁移代码与校验和不得修改，只能追加新迁移。
- 新程序只接受 `db_schema_version <= 自身支持版本`。高于程序版本时拒绝启动。
- 低于程序版本时必须执行迁移；Web 服务启动过程不得自动迁移。

## 5. 功能需求

### FR-5101：单一版本事实与 v0.6 v1 基线

1. 新增集中版本常量模块（建议 `quantide/storage_versions.py`），定义所有 storage/config/data/plugin/model 版本及兼容窗口；应用版本统一取自 `get_runtime_version()`。`quantide.__version__` 若保留为源码/构建回退，必须与 `pyproject.toml` 保持一致，并由一致性测试或发布核验守住，不得形成不受约束的第二份手写版本。
2. 全新数据库初始化必须建立基线：
   - `schema_migrations` 中写入 `version=1`、固定名称、校验和、应用版本和时间；
   - `PRAGMA user_version=1`；
   - 配置 manifest 与数据 manifest 写入 v1；
   - 新模型/插件缺省版本为 1，不强制改写已有用户文件。
3. v0.6 发布前必须统一 `pyproject.toml`、包 `__version__`、运行时版本、安装包 VERSION、文档和健康输出中的版本语义；不允许发布包仍以旧版本号冒充 v0.6。
4. 基线创建和版本读取必须离线、确定、无网络依赖。

### FR-5102：数据库迁移注册表与事务执行器

1. 建表：

   ```sql
   CREATE TABLE IF NOT EXISTS schema_migrations (
       version INTEGER PRIMARY KEY,
       name TEXT NOT NULL,
       checksum TEXT NOT NULL,
       applied_at TEXT NOT NULL,
       app_version TEXT NOT NULL
   );
   ```

2. 迁移以代码内不可变 registry 追加，至少包含：
   - `version`：唯一、连续、单调；
   - `name`：稳定标识；
   - `checksum`：迁移源码/步骤的稳定摘要；
   - `apply(connection, context)`：在事务中执行；
   - `verify(connection, context)`：迁移后只读校验。
3. 执行器必须：
   - 使用跨平台进程锁（建议现有 `filelock`）阻止并发表；
   - 在单个 SQLite 事务内执行 schema、回填和写入迁移记录；
   - 同一事务更新 `PRAGMA user_version`；
   - 迁移前后检查外键一致性、目标计数/关键不变量；
   - 已应用迁移的 checksum 不匹配时立即失败，不得重跑或覆盖；
   - 只前进，不执行 down migration。
4. 失败时数据库变更和迁移记录必须一起回滚；不得出现“数据已改、版本未记”或“版本已记、数据未改”。
5. 大批量回填必须有稳定顺序、可重复的筛选条件和失败位置诊断；不能一次性把不受控的大表读入内存。
6. 既有 `_init_tables` 只能作为建库/结构核对工具，并在迁移之后运行；不得用“启动时 add_column”替代非加法迁移。

### FR-5103：启动兼容性守卫与未版本化库处理

1. 应用在数据库打开后、业务路由/后台任务启动前，只读检查：
   - 是否有迁移表；
   - `schema_migrations` 与 `PRAGMA user_version` 是否一致；
   - 最低/最高已应用版本；
   - 当前程序支持版本；
   - config manifest 与 data manifest 版本是否高于当前程序支持版本。
2. 状态至少区分：
   - `CURRENT`
   - `MIGRATION_REQUIRED`
   - `DATABASE_NEWER`
   - `CONFIG_NEWER`
   - `DATA_LAYOUT_NEWER`
   - `UNVERSIONED_LEGACY`
   - `CHECKSUM_MISMATCH`
   - `VERSION_TABLE_INCONSISTENT`（`schema_migrations` 与 `PRAGMA user_version` 不一致）
   - `EMPTY` / `MISSING`（可初始化的空候选，绝不当作 `CURRENT`）
   - `UNKNOWN`（资料不足以判定，例如只有部分 profile 文件或存在未合并的 WAL）
   - `LOCKED`
3. `MIGRATION_REQUIRED`、`DATABASE_NEWER`、`CHECKSUM_MISMATCH`、`VERSION_TABLE_INCONSISTENT`、`UNVERSIONED_LEGACY`、`UNKNOWN` 必须阻止业务启动，并给出可执行的中文诊断；不得静默补列后继续。`EMPTY`/`MISSING` 只允许走全新初始化，不得冒充已初始化。config/data manifest 高于程序支持版本时同样阻止启动，不自动降级。
4. 未版本化旧库（v0.5 及更早）一律 fail-closed：识别后明确“不支持从该版本升级”，不提供 `adopt`，不补写版本标记，不写入、不删除任何数据，也不当作空环境重新初始化。v0.6 只从全新安装建立 v1 基线；升级支持从 v0.6 起的后续正式版本开始。
5. 服务健康接口扩展版本与迁移状态，但保持原有 `status/pid/edition` 字段兼容。

### FR-5104：配置版本与迁移

1. 配置目录新增原子写入的 `config_manifest.json`，至少包含：

   ```json
   {
     "config_version": 1,
     "app_version": "x.y.z",
     "updated_at": "ISO-8601"
   }
   ```

2. 配置迁移与数据库迁移使用独立版本链，但可由同一 `migrate apply` 编排；配置迁移记录在 manifest/迁移表上下文中可追溯。
3. 配置迁移必须：
   - 先备份再修改；
   - 保留未知顶层字段并记录告警，不得静默删除；
   - 对无法识别的关键字段 fail-closed；
   - 不与数据库事实产生只完成一半的状态。
4. 认证、API key、token 等敏感值不得出现在 manifest、日志、诊断 JSON 或错误消息中。
5. 用户扩展目录、策略目录和用户自定义文件默认只读兼容，不自动改写。

### FR-5105：数据布局、模型与插件版本

1. `data_home` 建立版本化 manifest（建议 `data_manifest.json`），至少记录：
   - `data_layout_version`；
   - 已知数据集/存储列表及 schema 摘要；
   - 写入应用版本和时间；
   - 可重建缓存标记。
2. 原始行情数据与派生物分级：
   - 账户/订单/成交/审计事实：必须迁移，不可静默丢弃；
   - 用户策略、扩展、模型元数据：保留并做格式兼容；
   - 因子面板、回测、研究等缓存：可标记失效并重建，不得冒充事实迁移；
   - 行情原始数据：默认只追加/复制布局，不做破坏性原地重写。
3. 模型 metadata 增加 `model_format_version`；加载不兼容模型时明确拒绝，不能静默解释成当前格式。
4. 外部因子/策略插件支持 `api_version`：
   - v1 既有插件缺省视为 1；
   - 不兼容插件被隔离并给出结构化诊断；
   - 单个不兼容插件不阻止内置功能和其他插件；
   - 系统不自动修改用户插件代码。
5. 数据布局迁移必须原子切换 manifest/目录标记；失败保留旧布局可读路径。

### FR-5106：升级备份与恢复

1. 提供一致备份能力，至少包含：
   - SQLite 一致快照（使用 SQLite backup API，而非复制正在写入的库）；
   - `config_manifest.json`、配置数据库和必要 JSON；
   - 模型/策略/扩展中属于用户事实的部分；
   - 数据 manifest 与迁移所需元数据；
   - `backup_manifest.json`：app/storage/config/data 版本、文件列表、SHA-256、创建时间、备份原因。
2. 完整 `data_home` 默认不是强制备份项；`--include-data` 可显式加入。UI/CLI 必须说明未包含的数据范围。
3. 必须解析实际 `factor_dir`/`strategy_dir`；位于配置目录外的用户目录默认纳入备份，若因体积/权限未纳入，备份 manifest 必须列出排除项和原因，不得静默遗漏用户事实。
4. 恢复必须：
   - 校验 manifest 和哈希；
   - 在服务停止时替换数据库/配置；
   - 恢复后再次执行 `doctor`；
   - 拒绝把备份恢复到版本不兼容的程序。
5. 迁移失败、备份失败、锁获取失败都不得继续切换新版本。

### FR-5107-A：官方 Agent Skill 的版本、部署与升级

1. 版本事实：官方技能包为 `millionaire-factor-mining/SKILL.md`（仓库内 `skills/` 与 `.github/skills/` 两份必须完全一致）。技能包 frontmatter 声明 `skill_version`，必须等于自身发布的 `app_version`；它作为 `VersionInfo.skill_version` 暴露，并与 `plugin_api_version` 做绑定校验——技能文档引用的插件契约版本低于当前 `plugin_api_version` 时判为不兼容。
2. 打包与部署：该技能随 wheel（`<dist-info>` 内 `skill/` 数据）与原生安装包（`<install_root>/skills/`）一起发布。安装包内的官方技能为**只读**内嵌资源，不得由用户或运行期进程就地改写；升级时随 `current` 原子切换一起更新。
3. CLI 导出：新增 `millionaire skill install [--target PATH] [--json]`：无 `--target` 时导出到当前安装的默认项目级 Skill 目录；带 `--target` 时导出到指定 Agent 目录（如 `.github/skills/`、`~/.claude/skills/`、`~/.config/opencode/skills/`）。输出稳定 JSON 信封，含 `skill_version`、目标路径、是否覆盖了旧版官方技能；不输出密钥。只覆盖本工具拥有的 `millionaire-factor-mining/` 目录，绝不改写或删除用户自定义的其它第三方 Skill 文件。
4. 升级与识别：升级时安装包内嵌的官方只读技能随 `current` 原子切换自动更新；对通过 `skill install` 挂载到外部 Agent 目录的副本，`doctor` / `migrate check` 读取其 frontmatter `skill_version` 并与当前 `app_version`、`plugin_api_version` 比对，低版本时标记 `SKILL_OUTDATED` 并给出重新执行 `millionaire skill install --target <path>` 的下一步命令。`SKILL_OUTDATED` 是警告级状态：不阻断服务启动、不改变现有退出码，但必须出现在 `doctor --json` 的 `diagnostics` 中。
5. 健康与 doctor 输出在 app/db/config/data/model/plugin 之外增加 `skill_version`；诊断中不泄露用户主目录以外的敏感路径内容。

### FR-5107：CLI、健康状态与安装器升级编排

1. 新增统一命令行能力：

   ```text
   millionaire doctor [--json]
   millionaire migrate check [--json]
   millionaire migrate apply --backup-dir PATH [--json]
   millionaire backup [--output PATH] [--include-data] [--json]
   millionaire restore --bundle PATH --target PATH [--json]
   ```

2. `doctor` 和 `migrate` JSON 使用稳定信封，输出 app/db/config/data/model/plugin 以及 `skill_version` 版本、迁移列表、备份目录和兼容状态；不输出密钥；外部 Agent 目录的旧版技能标记为 `SKILL_OUTDATED`（见 FR-5107-A）。
3. macOS 安装器升级顺序必须为：
   1. 解压/校验新版本到暂存目录；
   2. 用新运行时执行只读 `migrate check`；
   3. 停止旧服务和后台任务；
   4. 获取迁移锁并检查兼容性；
   5. 备份不可重建事实；
   6. 执行迁移；
   7. 切换 `current` 并启动新服务；
   8. 等待带版本校验的健康检查；
   9. 成功后保留旧程序和备份；
   10. 失败时停止新服务，恢复备份，切回旧程序并启动旧服务。
4. **迁移必须在切换 `current` 之前完成**；禁止先启动新程序再靠启动过程迁移。
5. Ubuntu/Windows 使用同一迁移服务；安装器不得复制迁移逻辑。
6. 健康检查必须验证 app 版本、db/config 版本和迁移状态，而不只是端口可连。

### FR-5108：已发布版本 fixture 与跨版本发布门禁

1. v0.6 正式发布时冻结脱敏升级 fixture（v1 基线），至少包含：
   - v0.6 全新初始化后的数据库（`schema_migrations` v1 与 `PRAGMA user_version=1`）；
   - config manifest/配置库；
   - 最小账户、订单、成交、持仓、模型元数据和插件登记；
   - 数据 layout manifest 与最小 Parquet；
   - 明确 checksum 和生成命令。
2. 以后每个版本新增迁移时，CI 必须跑：
   - 从 v0.6 fixture 依次迁移到当前；
   - 从上一发布版 fixture 直接迁移到当前；
   - 迁移后登录、账户事实、模型引用、插件发现和关键报告可读。
3. v0.6 首次发布前用测试专用后继迁移（v1→v2）证明“v0.6 基线 → 新 schema”基础设施；测试迁移不得进入生产 registry，也不得把成品 v0.6 暴露成真实 v2。
4. 同一产物重复安装不能替代跨版本升级测试。
5. 发布说明必须列出 db/config/data/plugin/model 版本变化、迁移耗时、备份建议和不可逆边界。
6. 若某发布版本无法直接升级，必须在发布前阻断，或提供明确导出/重建路径，不得让用户首次启动才发现。

## 6. 非功能需求

- **NFR-5101 原子性与 fail-closed**：迁移、配置修改、manifest 切换和恢复都必须可验证地全成功或保持旧状态；未知/高版本数据拒绝启动。
- **NFR-5102 可恢复性**：备份须能在服务停止时恢复并通过 `doctor`；失败升级不得留下新程序 + 半迁移数据的运行状态。
- **NFR-5103 安全**：备份/日志/JSON/异常不泄露密码、API key、token、会话密钥和完整账户敏感信息。
- **NFR-5104 离线与确定性**：迁移、校验、恢复不依赖网络或真实行情源；相同输入和迁移链得到相同版本与校验和。
- **NFR-5105 性能与磁盘**：迁移有进度/耗时日志；大数据回填分批；磁盘不足必须可诊断失败，不得静默跳过。
- **NFR-5106 互操作与可观察性**：CLI、安装器、健康接口和桌面控制器共享版本状态；错误码稳定、中文可执行。
- **NFR-5107 质量与仓库纪律**：遵守 `docs/quality.md` 全部复杂度/重复度/覆盖率/文件规模门禁；所有运行产物在源码树外；不新增 skip/xfail 规避。

## 7. 迁移编写规则

每个新迁移必须满足：

1. 只追加，不修改已发布迁移；已发布迁移 checksum 变更视为阻断。
2. 不导入 Web/后台服务/网络/真实数据源；只使用迁移上下文和本地存储。
3. 所有 DDL、回填和迁移记录在同一事务边界内；文件类变更先复制再原子替换。
4. 每个迁移提供 `verify`，至少验证行数、关键约束、空值/类型和外键一致。
5. 对“不可重建用户事实”必须有备份和恢复演练。
6. 对于无法自动迁移的配置/插件/模型，记录 `INCOMPATIBLE` 并阻止相关功能，不假装成功。
7. 迁移失败信息包含迁移名、阶段、失败表/文件、回滚结果和备份路径。

## 8. 建议实施工作包

1. **WP-5101 版本与基线**：版本常量、manifest、v1 baseline、发布版本统一。
2. **WP-5102 迁移内核**：registry、checksum、事务、锁、verify、`schema_migrations`；旧库只读识别并拒绝，不提供 adoption。
3. **WP-5103 启动守卫与状态**：只读兼容检查、错误类型、健康/doctor 数据模型。
4. **WP-5104 备份/恢复**：SQLite 一致快照、配置/模型/元数据、manifest 校验、恢复命令。
5. **WP-5105 配置/数据/模型/插件版本**：config manifest、data manifest、model/plugin 兼容读取。
6. **WP-5106 CLI 与安装器**：`doctor`/`migrate`/`backup`，macOS 安装器新顺序，Linux/Windows 接线。
7. **WP-5108 官方 Agent Skill 分发**：`skill_version` 事实与 `plugin_api_version` 绑定校验、wheel/原生包内嵌只读技能、`millionaire skill install [--target PATH] [--json]`、`doctor`/`migrate check` 的 `SKILL_OUTDATED` 识别且不覆盖第三方技能。
8. **WP-5107 跨版本门禁**：v0.6 v1 fixture、测试专用 v1→v2 迁移、失败注入、发布文档。

### 8.1 第 1 包交付边界（2026-12-03）

第 1 包只交付集中版本事实（`quantide/storage_versions.py`、`VersionInfo`）与可独立调用的只读检查接缝（`quantide/data/schema_guard.py`：SQLite、config manifest、data manifest 与组合 profile 状态），以及对应单测。**不接** CLI、启动守卫、基线写入、迁移执行、adopt、备份恢复、安装器或健康接口；这些留给后续工作包。只读检查不调用 `quantide/data/sqlite.py`，不创建目录、数据库、manifest、日志、journal 或迁移锁。

### 8.2 第 3 包已交付边界（2026-12-03）

- **SQLite v1 基线**：`quantide/migrations/baseline.py` 以冻结静态 SQL 作为 v1 唯一来源，`create_v1_database` 只面向不存在的外部目标；暂存库只读校验后以硬链接非覆盖发布，硬链接不可用时拒绝而非降级为 `replace`。重复调用已验证 v1 库为字节不变的幂等空操作；旧库、较新版、不完整结构或摘要异常一律拒绝且不改原文件。结构校验覆盖必需表、列、主键、外键语义、索引所属表/唯一性/partial/列排序/排序规则及恰一行 v1 迁移记录。
- **配置与数据 v1 清单**：`quantide/migrations/manifests.py` 提供单文件原语 `create_config_manifest` / `create_data_manifest`，只写入显式指定、位于源码树之外的空白目标；已有合法 v1 清单只读且不重写，保留未知字段；坏版本、较新版、同版本但关键字段不一致时拒绝且不覆盖。清单只含相对存储路径，明确区分必须保留的用户事实与可重建缓存，不读取或记录敏感配置。首次全新初始化生成一次不含敏感信息的随机 `profile_id` 并写入两份清单；完整入口要求两份清单的标识存在、格式合法且相等，避免两个各自完整的 profile 交叉配对后仍被当作 `CURRENT`。标识不绑定路径、应用版本或时间戳，匹配文件搬到新路径仍可检查；老库和缺标识产物不自动补写。单份清单原语允许独立生成产物，但不能让完整入口凭未配对状态返回 `CURRENT`。
- **统一生产 profile 检查**：`quantide/migrations/profile.py` 的 `inspect_production_profile` 是以后启动/CLI 使用的唯一完整入口。它一次读取数据库与两份清单，结合实际 v1 schema、生产 registry checksum、严格清单合约和 `profile_id` 配对；只有全部通过才返回 `CURRENT`。低层 `inspect_storage` 仅作版本初筛，不得作为启动依据。配对边界：`profile_id` 只绑定两份清单；数据库按 v1 结构、迁移历史和 checksum 校验，但没有独立标识，单独替换一张同样合法的 SQLite 文件不在本轮检测范围内，也不证明账户、配置内容或数据归属。备份/还原、联机一致性和安全认证同样不在本轮范围。
- **全新 v1 初始化（2026-12-03）**：`quantide/migrations/initialize.py` 的 `initialize_v1_profile` 接受显式、已存在、位于源码树之外的 config home 与 data home；`quantide.db` 和 `config_manifest.json` 写在 config home，`data_manifest.json` 写在 data home，省略 data home 时保持原同目录形态。两个根分别解析并拒绝源码树别名、非目录和相互嵌套；两处都确认全新后才允许写。已有完整 `CURRENT` 时只读返回且三文件字节不变；旧库、半成品、未知目录内容、较新版本一律拒绝且不写。首次创建对每个根使用唯一约定的空 `.lock` 文件做 filelock，按规范化路径稳定顺序取得并在锁后复查；不同 config home 共用同一 data home 时不会抢用既有 `data_manifest`。失败按阶段报告，已发布文件保留为不可启动的半成品，不清理、不自动修复。启动守卫、只读 `doctor` / `migrate check` 与版本感知 Web 健康接口已接入；迁移执行、安装器、备份、Skill 分发和冻结 fixture 仍未接入；v0.6 仍不支持从 v0.5 或更早升级。
- **Web 启动前存储守卫（2026-12-03，首片 + 验收修复）**：`quantide/migrations/startup.py` 的 `inspect_startup_profile` 在 Web 工厂打开任何写连接前做只读判断。真实入口 `quantide.app` 先跑守卫再导入页面模块和工厂；`quantide.app_factory.create_app` 也重复守卫，供直接调用方使用。已有数据库时先只读核对可读性与 v1 版本，再从持久化 `app_state.app_home`（其次同目录 `data_manifest`、再次显式 `QUANTIDE_DATA_HOME`）定位数据目录，最后用完整 `inspect_production_profile` 判定；拒绝时绝不回退默认家目录猜配。只有完整 `CURRENT` 才通过无 DDL 的 `SQLiteDB.open_existing` 打开，不再运行 `_init_tables` 补列/建表。legacy、较新版、半成品、清单缺失或配对/摘要不符均在写入连接、认证表、恢复任务、扩展加载和单实例检查之前 fail-closed，三个 profile 文件、目录内容和 sidecar 不变；另一个进程持有 profile 初始化锁时以 `LOCKED` 零超时拒绝，不等待、不抢占。全新候选使用与 initializer 相同的只读 freshness 规则：目录必须不存在，或只含本产品批准的脚手架（空初始化锁、`.session-key`/`.session-key.lock`）；含任何未知内容的目录直接拒绝，真实入口不会在导入页面前写出 session key 或清单。空目录保留既有全新入口，并在隔离路径上创建同目录 v1 profile；数据库已存在但缺少清单的目录不再当作全新环境。同进程复用已打开数据库时不再按路径/`db.init` 放行，而是用 live connection 验证真实数据库路径、已应用历史、校验和、冻结 v1 结构和两份清单配对，仍须得到真实 `CURRENT`；已验证的 live 复用保留。新装向导首次选择外部数据目录的配对见 8.3；已完成 profile 的换根迁移、迁移执行、恢复与安装器编排仍未接入；健康接口的版本快照见下一节。`doctor` / `migrate check` 已作为只读 CLI 接入，`backup` 候选包 CLI 已接入（见 8.5），详见 8.4。
- **版本感知 Web 健康快照（2026-12-03）**：`quantide/service/health.py` 从启动时已接受的严格 profile 结论生成不可变 `HealthSnapshot` 并挂到 `app.state`。已有 profile 使用启动决策中的 `CURRENT` inspection；全新安装使用 `initialize_v1_profile` 创建后的严格复查结果，绝不复用创建前的 `MISSING` 或常量。保留 `status` / `pid` / `edition`，新增 `readiness`（存储契约与运行时）、`business_ready`（向导/业务完成，独立于 Web 就绪）、`version`（app、db、config、data、plugin、model、CLI schema、真实 Skill 版本）和 `migration`（`state`、`pending`）。情况不明、未校验 checksum 或版本不匹配时，`readiness=false`、迁移状态为 `UNKNOWN`/`MIGRATION_REQUIRED`，不虚报 `CURRENT`。健康请求只读快照，不重新打开 SQLite、不探锁、不生成 sidecar、不执行迁移；响应不含 `startup_error` 原文、路径、`profile_id`、密钥或账户。根本拒绝启动的 profile 仍不注册业务、不启动服务，诊断走 CLI。`migration.state` 仅在已核验且三处版本都与本程序一致时为 `CURRENT`；较新 config/data/数据库分别给出明确兼容状态，低版本只有在 registry 确有迁移时才报 `MIGRATION_REQUIRED`，不造迁移。安装验收的等待与验证脚本已接入严格健康消费者，详见下一节；备份仍未接线。
- **安装验收健康消费者（2026-12-03）**：`quantide/service/health_acceptance.py` 提供纯判定 `check_health` 与轮询 `wait_for_health`；`scripts/wait_for_service.py` 与 `scripts/verify_installer.py` 共用它。默认严格模式要求 `readiness` 为真布尔、`migration.state=CURRENT` 且 `pending=[]`、`status=ok`，并核对 app/db/config/data 预期版本、`pid`（重启场景必须变化）与 `edition`；预期版本来自 `HealthExpectation.from_current()` 或安装产物内运行时，不取自响应。缺字段、非整数版本、旧服务或错误就绪均判失败；失败仅输出固定原因码，不回显响应值。`wait_for_service.py` 的 `--legacy-status-only` 只供非安装旧消费者显式选择，安装验收不会默认绕过（`install.sh` 显式传 `--strict`）；托盘/菜单存活检查继续使用旧 `pid` 合同。真实 loopback 短服务与隔离脚本测试覆盖接受、旧 `status=ok` 拒绝、错误版本、重启 PID、HTTP 503 重试与无泄漏；不执行安装、不碰真实服务。
- **停服 SQLite 冷快照原语（2026-12-03，单库内核）**：`quantide/migrations/backup.py` 的 `snapshot_stopped_database` 仅接受源码树之外、已停止、无任何 `-wal`/`-shm`/`-journal` sidecar 的普通 SQLite 文件，并在同一只读连接上要求生产 v1 checksum 与冻结 v1 结构校验为 `CURRENT`。它使用 `sqlite3.Connection.backup` 写入目标目录中的受控暂存文件，再次只读校验版本、结构与表集合，计算字节数与 SHA-256，最后以 `os.link` 原子不覆盖发布；POSIX 文件权限 `0600`，Windows 不宣称 POSIX mode。目标必须新建、父目录已存在且不在源码树（含 symlink 别名）；已有目标、错误/未版本化/带 sidecar 来源、目标暂存或发布注入失败都 fail-closed，只清理本次暂存，不覆盖或删除他人文件。用户表筛选使用 `NOT LIKE 'sqlite\_%' ESCAPE '\'`，避免下划线通配把 `sqliteX` 这类用户表误排除。该原语不覆盖 config/data/user 文件、不支持联机/WAL、不提供 CLI 或恢复。
- **单库备份清单（2026-12-03，严格子集）**：`quantide/migrations/backup_manifest.py` 为已发布的单库快照声明稳定 v1 清单 `backup_manifest.json`：`backup_version=1`、`scope=database_snapshot`、`complete_backup=false`、受控 `reason`、UTC `created_at`、`versions.db_schema`、`includes` 中仅 `database=true` 而 config/data/user_files 均为 false，以及固定相对路径 `config/quantide.db` 的实际字节数与 SHA-256。写入前重新校验快照版本/结构与摘要，只在全部通过后写入私有暂存文件并以硬链接原子不覆盖发布；既有或竞争出现的清单不覆盖、不删除，失败不留下清单，POSIX `0600`。只读校验严格检查字段集合、版本、范围、时间、固定相对路径、唯一文件项、实际大小与 SHA-256，并重新打开真实 SQLite 校验 v1 版本/结构；缺件、篡改、坏 JSON、超前版本、非法/重复/越界路径与 symlink 全部拒绝，且不修改任何文件。该清单只证明单库快照，不证明配置、完整行情或外部用户文件，不得被完整 profile 恢复或 `apply` 当作已验证合格备份；CLI、恢复与安装器接线仍在后续工作包。
- **三文件 profile 备份目录（2026-12-03，受控子集）**：`quantide/migrations/profile_backup.py` 的 `create_profile_backup` 只接受显式、仓外、已停止、通过完整 `inspect_production_profile` 配对与 checksum 校验的 v1 config/data 根，把恰好三个已知文件写入一个全新目标：`config/quantide.db`（复用 `snapshot_stopped_database` 冷快照）、`config/config_manifest.json` 与 `data_manifest.json`（原字节）。冻结这三个相对路径与角色；目标必须以一次独占 `os.mkdir` 新建、父目录已存在、不得等于/包含/被包含于任一来源根、不得是源码树或其 symlink 别名；已存在目录或并发占用一律拒绝且不触碰。文件用私有暂存 + `os.link` 原子不覆盖发布，完成清单最后发布作为完成边界；任何失败只删除能按 dev+inode（快照再核对 SHA-256）证明由本次创建的文件，绝不删除或改写他人文件、不 checkpoint 来源。发布前逐文件重读实际字节与 SHA-256，并再次用完整 profile 检查确认备份内数据库/清单配对与版本；清单声明 `scope=profile_core`、`complete_backup=false`、`restore_ready=false`、`versions={db_schema,config,data_layout}`、`includes` 仅 database/config_manifest/data_manifest 为 true，`config_files`/`market_data`/`user_files` 为 false。`verify_profile_backup` 只读：严格字段/布尔类型、固定三文件与角色、实际大小/SHA-256、重新打开 SQLite 校验 v1 结构并复验配对，拒绝缺件、篡改、坏 JSON、越界/绝对路径与 symlink。该目录不包含配置 JSON、行情、因子、策略、扩展、模型或外部用户文件，不是完整可恢复备份，不得被 `restore`/`apply` 或安装器当作合格备份；CLI、恢复、迁移应用与安装器接线仍未提供，不支持联机/WAL 源或 v0.5 及更早升级。
- **非核心用户文件受控暂存（2026-12-03，不发布清单）**：`quantide/migrations/user_staging.py` 的 `stage_user_files(config_home, data_home, destination)` 在同一显式、停服、配对的 v1 profile 上**重新生成**可信 inventory（不接受调用者自带的计划或数据类当读取授权），若存在任何 `unresolved` 则在写入前整体拒绝；随后只把计划中非核心、覆盖范围内的普通文件复制进一个全新、`0700` 的仓外私有目录，并返回稳定的备份相对路径/角色/字节/sha256 事实供下一轮清单使用。核心 `quantide.db`/`config_manifest.json`/`data_manifest.json` 不复制（既有冷快照与三文件 `profile_core` 合同不变），行情、缓存、日志、会话密钥、锁与可能的 sidecar 均由 inventory 排除而不暂存。目标必须以独占 `os.mkdir` 新建、父目录存在、绝对且无 `..`、位于源码树之外、不与 config/data/用户工作区相等或互相包含；已存在目标零写入拒绝。相对路径逐段校验（空段、`.`/`..`、反斜杠、盘符、绝对路径、NUL/控制字符、`ntpath.isreserved` 覆盖的 Windows 设备名/非法字符/尾部点空格，含 `COM¹`/`LPT²` 与扩展名包裹的保留名、大小写或文件/目录类型冲突）一律宁拒绝不误写。复制用 `O_NOFOLLOW` 打开来源、`O_EXCL` 新建目标（平台有 `O_BINARY` 时一并请求），二进制流式写入并计算 SHA-256；来源以实际打开描述符取得的 dev/inode/size/mtime 绑定计划。目标从记录的根到叶逐段核对目录类型 + dev/inode，任一祖先缺失/链接/身份不符即停止，写入、重读与清理都不沿失去归属的路径访问后代；来源复核通过后、返回成功前再做目标树终检，只沿已验证归属的目录核对目录/文件集合与计划精确相符，期望文件以实际打开 fd 的归属/字节/SHA-256 匹配，计划外项只拒绝不读取不移除。任一不符即失败；根或中间目录被替换后不再按旧路径写入或删除。失败只清理本次祖先链可证明归属的文件与目录，绝不删除源、已有或并发放入的文件；不写任何可误认为完整备份的清单。共享 workspace 去重后只暂存一次并记录限制；任何被省略的空目录（含空树根）都记录限制，不视为恢复已就绪；不宣称联机或对抗并发替换的原子快照、终检之后的外部变更，也不宣称已验证 Windows 原生环境。错误与公开 `summary()` 不回显绝对源路径或文件内容，`complete_backup=false`、`restore_ready=false`。
- **内部候选包恢复演练（2026-12-03，非生产恢复）**：`quantide/migrations/restore_drill.py` 的 `restore_candidate_bundle(bundle_root, sandbox)` 只接受 `verify_profile_bundle` 已严格校验的停服候选包与一个显式、仓外、全新的私有沙箱，按候选包声明的 profile 根布局在沙箱内新建单一 `profile/` 根（同目录）或 `config/`、`data/` 两个根（分离）及工作区，恢复 SQLite 快照与两份原始配对清单，并按受控角色/布局把非核心用户事实映射进沙箱；只在恢复出来的数据库里重定位配置行，不按快照绝对路径写回原处或探测真实用户目录，也不修改候选包。候选包格式版本 3 为每个工作区携带一个受控、无原机路径的布局事实（隐式默认/显式本地默认/显式外部/共享归属），并携带受控的 profile 根布局事实（same_directory/separate），均由写入端从已检查的实际 profile 计划产生；更早或缺少这些事实的包在清单阶段拒绝而不是猜测。`verify_profile_bundle` 在严格校验 core/快照哈希与结构后，只读从包内已验证快照取 `factor_dir`/`strategy_dir`（不访问旧主机），用与恢复相同的纯规则把该事实与设置的空/非空或相等、活跃与留存角色、共享排除/限制统一交叉校验；仅改包级 JSON 的恶意重标在验包阶段即拒绝且错误不泄露路径；但仅凭非空历史字符串无法证明“无其他证据的空 local/external”之间的恶意重标，本原语不作此承诺。恢复复用同一规则：空值只匹配隐式默认并保留为空、使用沙箱 `config/<name>` 隐式默认根（活跃文件为 base role）；显式本地默认指向沙箱 `config/<name>`；显式外部指向沙箱 `<name>` 独立根，即使外部根本身是空的也重建该有效根，同名本地 `_local` 文件作为留存副本保留；角色/路径自相矛盾、事实缺失或与存储值/布局冲突时受控拒绝，不凭目录后缀或旧绝对路径猜测。无签名包不证明历史主机状态，本入口只重建有效工作区根，不声称保留所有嵌套空目录或其元数据。`app_home` 非空时重定位到沙箱 data 根；同目录恢复的 data 根与 config 根相同，空 `app_home` 由该根内的 data 清单定位，启动守卫/doctor 必须解析到沙箱而不是默认行情目录。完成后用 `require_current_profile` 要求实际沙箱目标为 `CURRENT`、核对 `profile_id` 配对保留，并回读恢复数据库的实际设置、从这些有效目录核验业务文件（而非只检查沙箱存在同名字节）。首片支持分离 profile 与可离线证实的共享外部工作区：共享恢复只在候选包带受控去重证据（共享限制 + `user-files/strategies` 的 `duplicate_source` 排除）、factor 为保留方、两项存储设置非空且字面相等时进行，重建一个沙箱 `factors` 活跃根并把两项设置指向它；反向也要求互证：已核验 SQLite 中两项非空且字面相等时必须同时存在共享声明，否则受控拒绝，避免自洽但冲突的清单把本地留存副本变成活跃策略。同名 `_local` 留存副本各自保留在 `config/factors`/`config/strategies` 且不挤占活跃目录；空共享根重建一个空活跃根；两项都空仍按两个隐式默认处理；不同原始字符串不当作等价平台别名，证据冲突或无法证实的工作区/重复角色映射受控拒绝。已知空目录限制照常保留；沙箱路径在首次写入前按字面检查绝对、无 `..`、父链无用户创建的 symlink（仅允许既有受信平台前缀 `/tmp`/`/var`/`/etc`/`/home` 作为祖先），已存在、与包重叠或位于源码树内零写入拒绝。每次打开目标、复核或重定位 SQLite 前都沿本次创建的目录链重新核对类型 + dev/inode，文件身份取自实际创建 fd 而非事后路径认领；SQLite 读写只针对已核验身份的既有库、不静默创建空库。首次写入失败（含 ENOSPC）转为受控错误并只清理本轮可证明归属的产物，中途外来替换/新增内容保留，不删除任何仓外真实文件，也不留就绪标记。该入口不是生产 `restore`/`apply`，固定 `complete_backup=false`、`restore_ready=false`，不恢复默认排除的行情、会话秘密或 Skill 目标登记；不接生产 CLI/安装器/服务。

- **候选 profile 包组装与离线只读校验（2026-12-03，不放行恢复）**：`quantide/migrations/backup_bundle.py` 的 `create_profile_bundle(config_home, data_home, destination, reason=...)` 在同一显式、停服、配对 v1 profile 上组装候选包，scope=`profile_bundle_candidate`，固定 `complete_backup=false`、`restore_ready=false`。入口自行重新生成可信 inventory，绝不接受调用者提供的子目录或摘要作为授权；先在全新独占目标建 `profile_core/` 并复用 `create_profile_backup`（SQLite backup-API 一致快照 + 两份原字节清单 + 内部 `backup_manifest.json`），再在 `user_files/` 复用受控暂存。两阶段前后重新生成 inventory 并要求 `config_home`/`data_home`/`workspace_roots`/items/exclusions 完全一致且覆盖完整，核对核心清单与来源同源（清单原字节哈希一致）及暂存集合与计划一致；源在两阶段间变化即失败且不发布清单。目标从首次写入即独占新建、绝对、无 `..`、源码树外、不与来源/工作区相等或互相包含，已存在目标零写入拒绝。写入/重读/清理沿用从记录根到叶逐段核对类型 + dev/inode 的归属链；`bundle_manifest.json` 只在全部部件验证通过后独占发布，失败只清理祖先链可证明归属的产物、保留外来/替换内容、绝不留成功标记。数据库项明确记录 SQLite 快照哈希而非来源库原字节。`verify_profile_bundle(bundle_root)` 只接收包根、离线可用：重放 `verify_profile_backup(profile_core)`（SQLite 完整性与清单配对）、校验包级字段/布尔/版本/scope、`profile_core/` 与 `user_files/` 双方精确文件集合、逐条角色/来源/字节/SHA-256、包相对路径无越界/绝对/链接，拒绝缺件、多件、跨目录声明、错误字段/哈希与篡改；读任何声明文件内容前先复用 writer 的可移植路径规则（段、绝对/盘符、反斜线、`<>:"|?*`、控制字符、设备保留名、尾点/尾空格、大小写与目录前缀/文件-目录别名），拒绝 writer 不可能发出的路径且不依赖主机文件系统；诊断不回显绝对源路径、秘密或用户数据。未签名清单不能认证恶意整体重制；默认不含行情、空目录与共享角色映射限制照旧记录；`skill install` 写入的 `config/skill-targets.json` 作为本机目标登记整体排除（不复制、不读取/遍历其列出的 Agent 路径、绝对路径不入清单/摘要），故候选包不携带导出目标位置，恢复后需由 `skill install` 重新注册本机导出根；恢复演练与配置重定位/共享工作区恢复语义另片验收，本片不接生产命令/恢复/apply/安装器。
- **只读文件清单计划（2026-12-03，不复制）**：`quantide/migrations/backup_inventory.py` 的 `plan_profile_inventory(config_home, data_home)` 在已校验、显式、停服的 v1 profile 上生成确定性的只读计划，不写、不删、不 checkpoint 来源。它从该 profile 自己的数据库只读读取 `app_state.factor_dir`/`strategy_dir`（空值取该 profile config home 下的 `factors`/`strategies`，绝不读取当前进程全局 settings、环境或默认家目录），把三份核心文件、已知 config-home 事实（`extensions`、`providers`、`models`、`backtest_logs`、`audit-reports`、`factor-tracking`、`strategy_runtimes.json`、`consistency_report.json`、`wind-tunnel-records.json`、`backtest-audit-bindings.json`、`monthly-intents.json`）以及外部因子/策略目录按稳定、去重的备份相对布局列出。默认工作目录缺失视为可选（允许），但一旦存在就必须是普通目录：普通文件、损坏/循环 symlink、不可读、`~` 账户无法解析、相对路径、与 profile 根重叠、路径中含 NUL 等非法字节、或任一用户可控祖先组件为 symlink 都记受控 `unresolved`（NUL 记 `unsafe_path`、祖先链接记 `symlink`；根级平台别名仅限实际系统路径 `/tmp`/`/var`/`/etc`/`/home` 作为祖先，用户可创建的更深 symlink 与最终组件链接一律拒绝；`..` 在逐段检查后才归一）。显式配置的路径中，缺失的中间前缀、非目录前缀或其他不可达前缀立即记 `unreachable_prefix` 的受控 `unresolved`，不继续 canonicalize 到其他目录；缺失的最终组件记 `missing_configured_directory`。这与「未配置时可选默认目录缺失仍允许」区分开。任何 allowed canonicalisation 都不会把原本不可遍历的路径变成有效，也不会跳过后续用户链接检查；正确 canonical 的外部目录仍可计划。遍历只读取普通文件：FIFO/socket/设备等特殊文件不打开、不哈希、不无界等待，记 `unresolved`；目录枚举失败（含顶层 config root）也记受控 `unresolved`。排除只基于 profile 明确证据（`logs`、`samples`/`market-snapshots`、`baostock-budget.json`、`.quantide.pid`、`.session-key`、已知锁文件）——不再按 `*.lock`/`*-wal` 等泛后缀全局丢弃；`skill install` 写入的 `config/skill-targets.json` 作为本机目标登记整体排除（不复制、不读取/遍历其中列出的 Agent 路径、绝对路径不入清单/摘要，仅普通文件时排除，同名目录/链接/特殊文件仍受控 `unresolved`）；用户树里的 `requirements.lock` 照常纳入，名字像 sidecar 但无法证明可丢的文件记 `possible_sqlite_sidecar` 的 `unresolved`，确知凭据不读取/不回显。两个外部根互相嵌套（任一方向）时都记 `nested_workspace` 的 `unresolved`，不重复计划同一 `shared.py`；精确同源仍按角色去重并保留 `duplicate_source` 说明。完整行情目录仅标注为默认不纳入。失败或来源变化 fail-closed；末尾 `_require_source_unchanged` 只复核核心三文件，非核心清单只是只读观察，不宣称写入阶段所需的一致性保证。公开 `summary()` 只含角色、备份相对路径与原因码，绝对源路径仅保留在内部计划对象；`complete_backup=false`、`restore_ready=false`，不是完整备份，也不提供复制、清单发布、CLI、恢复、`apply` 或安装器接线。
- **当前未接**：安装器迁移编排、完整备份/恢复清单与文件覆盖、冻结升级 fixture 和真实 profile 自动初始化。`inspect_storage` 仍由调用方显式传入路径。本包交付均未宣称 AC-5101/AC-5110/AC-5111 的完整生产旅程通过。

### 8.3 第 4 包新装数据根配对（2026-12-03）

- **首次选择独立数据目录**：`quantide/migrations/pairing.py` 提供 `preflight_data_home` 与 `pair_new_data_home`。新装向导第一次保存时，`save_runtime_config` 在 `init_completed` 为 false 的阶段只读校验 config 清单取得 `profile_id`，并在写入探测创建目录之前预检目标；目标必须是源码树之外、非符号链接、与 config home 互不嵌套的全新目录。`pair_new_data_home` 只为该目标发布一份 `data_manifest.json`，复用 `create_data_manifest` 与严格 v1 校验，只复制 config 的 `profile_id`。
- **幂等与拒绝矩阵**：目标已有同一 profile 的严格 v1 数据清单时视为重试，即使目录现在已有行情数据也接受，且清单字节、inode、mtime 不变；其他 profile 的清单、旧行情目录、未知内容、符号链接、嵌套目录和源码树路径一律拒绝，不覆盖、不删除并发写入的文件。同目录 profile 缺少数据清单时拒绝补写，默认同目录兼容保持不变。
- **持久化顺序**：只有配对成功后才用 `dataclasses.replace` 构造新 `AppState` 并保存 `app_home`；保存失败回滚进程缓存，已保存路径和旧目录不变。清单发布与 `app_state` 保存跨文件、跨 SQLite，不宣称原子；极端情况下可能留下已配对清单但状态未保存，重试会以幂等路径接受该清单。
- **已完成 profile 的安全边界**：本轮只允许保存规范化后相同的数据路径，用于设置页重新保存因子/策略目录或网络参数；不同数据根明确拒绝，不建清单、不迁移、不删除旧数据。换根迁移、备份/安装器、CLI、健康/版本 payload 仍不在本轮范围；v0.6 及更早不支持升级/adopt。
- **Web 冷启动证据**：真实 `/init-wizard/step/3` 表单选择仓外新目录后，config 与 data 清单的 `profile_id` 一致，持久化 `app_home` 指向外部根；同一路径重复保存不改写清单；关闭 SQLite 并用新进程启动真实工厂时，启动守卫、`/api/health` 与初始化重定向均通过。e2e 使用正常行情测试桩，但不绕过存储检查。

### 8.4 只读 CLI：`doctor` 与 `migrate check`（2026-12-03）

- **入口与分发**：`quantide/service/upgrade_cli.py` 提供 `diagnose`、`doctor_payload`、`migrate_check_payload` 和 `render_text`。`quantide/cli.py` 在 `main()` 中于 research runtime、Web 导入、dotenv 和 SQLite 初始化之前分发 `doctor` / `migrate check`；导入 `quantide.cli` 不再经 `research_cli` 加载研究依赖，诊断路径也不初始化 SQLite、不导入 Web。`migrate` 缺少子命令时返回 `2`，不进入任何运行路径。
- **判定复用**：严格定位与状态判定复用 `inspect_startup_profile`（含持久化 `app_state.app_home`、同目录清单、显式 `QUANTIDE_DATA_HOME` 与锁探测）和 `inspect_production_profile`，不做路径猜测、不把低层版本初筛当作 `CURRENT`。`CURRENT` 之后才用 `plan_migrations(PRODUCTION_REGISTRY)` 计算 pending；生产 registry 只有 v1 基线，因此 pending 必为空，不虚构待执行步骤。测试专用 v1→v2 registry 只注入服务函数验证 `MIGRATION_REQUIRED`。
- **零写入**：不创建配置目录、数据库、清单、锁或 SQLite sidecar，不 checkpoint 未合并 WAL，不修改已有锁文件；遇到 WAL/shm/journal 内容、半成品、权限或未知状态 fail-closed 为 `UNKNOWN`。诊断只使用固定文案，不回显原配置、账户、secret 或绝对路径。
- **版本事实**：输出应用版本、数据库 schema 与目标、配置、数据布局、模型格式、插件 API、CLI schema 与 Skill 版本。官方 Skill 尚未随安装包分发，`skill` 为 `null`，文本显示“未分发（待后续工作包接入）”；不造 `SKILL_OUTDATED`。
- **退出码**：`0` = `CURRENT`；`2` = `MISSING`/`EMPTY`（配置不可用于检查，不当作迁移成功）；`3` = `MIGRATION_REQUIRED`；`4` = `DATABASE_NEWER`/`CONFIG_NEWER`/`DATA_LAYOUT_NEWER`/`CHECKSUM_MISMATCH`/`UNVERSIONED_LEGACY`/`VERSION_TABLE_INCONSISTENT`/`UNKNOWN`；`5` = `LOCKED` 或其他执行/磁盘失败。v0.5 或更早的未版本化数据库只读拒绝并说明不支持，不提供 adopt/补写，也不提示尚不存在的执行命令。
- **回归证据**：单测覆盖状态/退出码、测试专用 v1→v2 pending、空根、旧库、较新版、错 checksum、错配对、半成品、锁、未合并 WAL 与路径不外泄；仓外 subprocess e2e 在阻断 socket 的新解释器中验证 `CURRENT` 配对搬家、空根不创建、legacy/newer/checksum/错配对/锁拒绝，并比较前后文件快照、确认未导入 Web、未初始化 SQLite。未覆盖迁移执行、备份/恢复、健康、安装器或 Skill 分发。

### 8.5 备份 CLI：`backup` 候选包首片（2026-12-03）

- **入口与分发**：`quantide/service/backup_cli.py` 提供 `backup_create`、`backup_verify`、`activity_payload` 与 `render_text`；`quantide/cli.py` 新增 `backup`、`backup verify`、`backup activity` 并在 research runtime/Web 导入/SQLite 初始化之前分发。`--json` 复用共享信封，文本模式输出可读摘要；来源定位复用 `inspect_startup_profile`，不做路径猜测。
- **成功语义**：`backup --output PATH` 只在显式、隔离、已停止且 `CURRENT` 的 profile 上创建默认范围候选包，创建后再从发布字节独立只读验包；只有两步都成功才报告“已验证的候选包”。JSON 固定 `scope=profile_bundle_candidate`、`complete_backup=false`、`restore_ready=false`，列出核心/用户文件、工作区布局、排除项与限制，不回显源路径、账户、会话密钥或配置值。
- **停止前置条件**：新增 `quantide/migrations/activity.py`。只读探测运行中服务的实例锁 `<config>/.quantide.pid.lock`、初始化锁 `quantide.initialize.lock`（分离 data 根另探一处）与迁移锁 `quantide.migrate.lock`；被持有即 `RUNNING`/`INITIALIZING`/`MIGRATING`，链接/非普通文件/权限或平台原语不可用即 `UNKNOWN`，都不当作已停止。探测以只读 `flock` 完成，不创建缺失锁、不等待、不抢占、不截断或改写已有锁文件。`exclusive_profile` 在探测通过后以零等待持有初始化锁，使备份期间新启动的服务被启动守卫拒绝；缺失的锁文件不创建，安装的 `filelock` 若在释放时删除初始化锁，则命令创建并删除同名空脚手架以保持源目录字节一致。已越过守卫的并发启动由写入端前后两次 inventory 比对兜住；不依据端口、PID 或“无 WAL 文件”自证停止。
- **拒绝范围**：`--include-data` 在任何写入前以退出码 `2` 拒绝，绝不接受后静默漏掉行情；缺少 `--output` 同样在读取来源前以退出码 `2` 拒绝，因为尚无安全的默认输出位置。当前工作目录与系统临时目录不是持久备份位置，命令不把它们当默认值、也不自动创建默认目录；拒绝信息给出显式示例并说明目标须仓外、父目录已存在且尚不存在、无 `..`、不经过用户符号链接、不与 profile/工作区/源码树重叠。已存在/重叠/源码树内目标零写入拒绝；来源损坏、配对/校验失败或候选包无法验证以 `4` 拒绝；锁、磁盘或写入失败以 `5` 拒绝。候选包不能用于 `migrate apply` 或安装器升级，也不恢复行情、会话秘密或 Skill 目标登记。
- **显式行情清单规划（内部，未接 CLI）**：`plan_profile_inventory(..., include_data=True)` 通过 `quantide.migrations.market_data_inventory.scan_market_data` 从实际配对 profile 的 `data_home` 枚举冻结的 `DATA_STORES`，逐项分类 `present`/`missing`/`duplicate`/`unresolved`。同目录 profile 只规划 `data/`，核心文件与本地 `factors`/`strategies` 以去重清单报告而不重复计算；已知 store 锁排除，`.session-key` 与 `skill-targets.json` 不打开即排除；符号链接、特殊文件、不可读、未知内容、与核心/用户资产重叠的 store 记 `unresolved`，不跟随、不静默丢弃。默认 `include_data=False` 的清单、`complete_backup=false`、`restore_ready=false` 与 CLI 的 `--include-data` 拒绝行为保持不变。
- **验包**：`backup verify --bundle PATH` 仅凭包根离线复验，原 profile 目录移走后仍可用；能发现缺件、多件、链接、跨目录声明与哈希篡改。
- **回归证据**：单测覆盖真实锁探测/持有、缺失锁不创建、源目录字节不变、创建+验包、文本/JSON 契约、缺 `--output`、`--include-data`、已存在/重叠目标、活动服务/初始化锁、损坏来源、原目录移走后验包与篡改检测。仓外 subprocess e2e 用真实 CLI 建同目录 profile（手写业务行、外部策略、本地因子、模型/报告、默认排除行情标记），验证创建+验包、源与包字节稳定、无默认行情目录创建、两类锁拒绝零写入、损坏来源不误报、移走来源后验包、两个隔离沙箱完整恢复演练与真实 `doctor` 仍为 `CURRENT`。

### 8.6 离线恢复 CLI：`restore` 全新空目录（2026-12-04）

- **入口与分发**：`quantide/service/restore_cli.py` 提供 `restore_bundle` 与 `render_text`；`quantide/cli.py` 新增 `restore --bundle PATH --target PATH [--json]`，与 `backup` 一样在 research runtime/Web 导入/SQLite 初始化之前分发，避免恢复过程依赖业务运行时。
- **成功语义**：只接受 `backup` 发布的候选包，先用 `verify_profile_bundle` 全量离线复验（不接受调用者传入清单/摘要/`verified`/`restore_ready`），再用 `restore_preflight.plan_rehearsal` 与既有 drill 的同一套 profile 根布局、受控工作区事实与共享工作区证据规划，最后 `restore_candidate_bundle` 在目标内重建，并用生产 inspector 要求目标实际为 `CURRENT` 且 `profile_id` 配对一致。JSON 报告新的 config/data home、`profile_id`、文件数、工作区、排除项与限制，固定 `scope=profile_bundle_restore`、`complete_backup=false`、`restore_ready=false`、`replaced_existing_profile=false`、`market_data={included:false,policy:untouched}`。
- **目标与拒绝范围**：`--target` 必须是显式、仓外、父目录已存在且尚不存在的新目录；已存在、源码树内、与候选包或默认行情根重叠、祖先含用户符号链接、同 profile/不同 profile 既有内容、含秘密或未知内容的目标均在首次写入前以退出码 `2` 拒绝且保持原内容不变；活动/初始化/迁移或无法判定的锁状态以 `5` 拒绝。候选包损坏、不兼容、布局不受支持或缺少受控证据以 `4` 拒绝。命令不覆盖既有 profile、不提供回滚，也不恢复默认行情、会话秘密或 Skill 目标登记；候选两标志保持不变。
- **回归证据**：单测 `tests/unit/quantide/service/test_restore_cli.py` 覆盖真实分离 profile 的备份→移走来源→恢复、独立 SQLite 业务行/模型/因子核对、生产 inspector 与启动守卫 `CURRENT`、已存在目标零写入、篡改包 `4`、缺失包 `2`、源码树内目标拒绝、缺参数与文本契约；e2e `tests/e2e/test_v06_restore_cli.py` 用真实 `python -m quantide.cli` 子进程验证同一链路、源目录与包字节稳定、真实 `doctor --json` 仍为 `CURRENT`、已存在目标与篡改包拒绝、文本输出不回显源路径。

### 8.7 冻结 v0.6 v1 基线与测试侧后继升级（2026-12-04）

- **冻结物**：`tests/assets/upgrade/v06_v1_baseline/` 是同目录配对、脱敏、字节可复现的真实 v1 profile：`quantide.db`（v1 业务表 + 账户/订单/成交/持仓/资产/组合/策略/回测日志 + `user` 登录表 + fixture 专用非加法账本）、两份 v1 清单、`data/calendar.parquet` 与 `data/bars/daily/` 最小行情、外部因子、模型工件与元数据、`strategy_reports.json`，以及独立预期 `expected.json`（各文件 SHA-256、业务行、模型引用、报告指纹、管理员测试口令）。构建命令 `tests/assets/upgrade/build_v06_baseline_fixture.py --output <仓外目录>` 重新生成同字节；Parquet 不压缩、不写统计，SQLite 固定页大小与日志模式。管理口令是公开的测试值，清单使用固定非敏感 `profile_id`，不含 token、真实账户或 broker 数据。
- **测试侧后继迁移**：`tests/unit/quantide/data/test_v06_baseline_upgrade.py` 用 `PRODUCTION_REGISTRY.with_migration(...)` 仅在测试注册一个非加法 `v1→v2`（列改名、回填、类型规范化、新必填列、索引），覆盖 `plan_migrations` 只读列出、`apply_migrations` 真实执行、v2 校验失败四部分全回滚。生产 registry 仍只暴露 v1 基线，测试迁移不进入生产；v0.6 程序面对 v2 库按 `DATABASE_NEWER` 拒绝。
- **非加法 verify oracle（AC-5109）**：v2 的 verify 只用 `expected.json` 中固定的迁前事实与目标行核对，**不复算 apply 的 CASE/乘法**，并校验行数/标识不变、旧列保留时新旧值一致、必填列无 NULL、`typeof()` 存储类型与关系映射（同一原状态只对应一个 code）。独立反例 `ac5118-frozen-independent` 的三种错法（删行、`filled→0`、`status_code` 写文本）此前都能提交 v2，现在逐一被 verify 拒绝。测试还用真实迁移事务驱动 `row_loss`/`mapping`/`wrong_type`/`wrong_amount`/`null_value`/`stale_status` 六种错误 apply，断言失败阶段为 `verify`、`rolled_back=True`，且旧列/三行/历史/`user_version` 全部保持 v1。
- **升级后读取**：经生产读取路径核对登录（auth repository 正/错口令）、订单/成交/持仓/资产/组合（`SQLiteDB`）、模型 `ModelStore.load_ref`、外部因子 `discover_factor_plugins`、关键报告 `load_report`/`current_badge`，以及 `data/calendar.parquet` 与日线经真实 `Calendar`/`DailyBars` 读取。
- **证据**：单测 **18 passed**（含 6 个错误 apply 反例与 1 个正确 apply 对照）；仓外 `v06-ac5118/evidence.py` **35 facts**，先记录生产 registry 无 v2 / v0.6 拒绝 v2 库的红灯，再验证重建字节一致与升级后业务可读；`v06-ac5109/evidence.py` **24 facts**，覆盖独立 oracle、六种错误 apply 的回滚，并直接对主审三个已提交 v2 的反例库重跑严格 verify（全部拒绝）。跨“上一发布版→当前”门禁要等第二个正式版本，本片不伪造。

## 9. Review 重点与待决策

1. 是否接受“应用启动绝不自动迁移”的强约束。
2. 备份默认范围是否只覆盖不可重建事实；完整数据是否必须显式 `--include-data`。
3. CE 升级支持范围是否承诺所有正式已发布版本，还是最近 N 个版本；迁移链本身覆盖所有自 v0.6 起的正式版本。
4. 插件/模型 `api_version`/`format_version` 是否写入 metadata，还是仅保留缺省 v1 兼容。
5. macOS 安装器失败时是否允许自动恢复备份；若备份包含大体积行情，是否改为恢复事实数据并保留旧布局。
