# 版本化升级与存储演进 — 主规格（Spec）

- **Spec ID**：`v0.5-002-versioned-upgrade-foundation`
- **状态**：`Draft for review`。本文定义待实现合同，不代表功能已交付。
- **创建日期**：2026-11-18
- **关联**：[用户故事](story.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。
- **上游依赖**：`v0.5-001` 的产品边界、路径纪律、质量门禁与原生安装/验收体系。

## 1. 背景与现状

v0.5 是首个正式发布候选版本。发布后，以下事实必须持续可读：

- 账户、认证、订单、成交、持仓、组合与审计事实；
- 用户策略、外部因子插件、风险扩展、配置、模型与运行规格；
- 可重建的因子/面板/回测缓存；
- Parquet 行情数据、交易日历、停牌/涨跌停等基础数据。

当前实现只能覆盖有限情况：

- `quantide/data/sqlite.py:224` 的 `_init_tables` 使用 `if_not_exists`，`quantide/data/sqlite.py:243` 只补缺失列和索引；不能改名、改类型、回填、处理约束或配置语义。
- `quantide/data/models/daily_bars.py:77` 与 `quantide/service/model_store.py:147` 是局部特例迁移，不是统一版本链。
- `scripts/packaging/install.sh:44` 的 rollback 只恢复上一程序版本和服务，不恢复被新版修改的数据。
- `scripts/verify_installer.py` 主要重复安装同一产物，不能证明“旧发布版 → 新发布版”。
- `pyproject.toml:5`、`quantide/__init__.py:5` 仍为 `0.3.1`，而产品/验收使用 v0.5 标识；发布前必须形成单一、可核对的运行时版本事实。

因此本规格先建立**版本化存储与升级基础设施**，不新增业务功能。

## 2. 目标

1. 在 v0.5 发布时冻结：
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
- 不承诺任意第三方修改过的数据库可迁移；只支持本产品写入或明确 adoption 的版本。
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

### FR-5101：单一版本事实与 v0.5 基线

1. 新增集中版本常量模块（建议 `quantide/storage_versions.py`），定义所有 storage/config/data/plugin/model 版本及兼容窗口；应用版本统一取自 `get_runtime_version()`，不得再维护第二份手写版本。
2. 全新数据库初始化必须建立基线：
   - `schema_migrations` 中写入 `version=1`、固定名称、校验和、应用版本和时间；
   - `PRAGMA user_version=1`；
   - 配置 manifest 与数据 manifest 写入 v1；
   - 新模型/插件缺省版本为 1，不强制改写已有用户文件。
3. v0.5 发布前必须统一 `pyproject.toml`、包 `__version__`、运行时版本、安装包 VERSION、文档和健康输出中的版本语义；不允许发布包仍以旧版本号冒充 v0.5。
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
   - `LOCKED`
3. `MIGRATION_REQUIRED`、`DATABASE_NEWER`、`CHECKSUM_MISMATCH`、`UNVERSIONED_LEGACY` 必须阻止业务启动，并给出可执行的中文诊断；不得静默补列后继续。config/data manifest 高于程序支持版本时同样阻止启动，不自动降级。
4. 对 v0.5 前开发/候选库，可以提供一个显式、受限的 `migrate adopt --from v0_5_candidate`：
   - 仅在结构完全符合 v1 基线时成功；
   - 记录 adoption 来源和校验和；
   - 不能猜测任意旧库。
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

1. v0.5 发布时冻结脱敏升级 fixture，至少包含：
   - v0.5 初始化后的数据库；
   - config manifest/配置库；
   - 最小账户、订单、成交、持仓、模型元数据和插件登记；
   - 数据 layout manifest 与最小 Parquet；
   - 明确 checksum 和生成命令。
2. 以后每个版本新增迁移时，CI 必须跑：
   - 从 v0.5 fixture 依次迁移到当前；
   - 从上一发布版 fixture 直接迁移到当前；
   - 迁移后登录、账户事实、模型引用、插件发现和关键报告可读。
3. 同一产物重复安装不能替代跨版本升级测试。
4. 发布说明必须列出 db/config/data/plugin/model 版本变化、迁移耗时、备份建议和不可逆边界。
5. 若某发布版本无法直接升级，必须在发布前阻断，或提供明确导出/重建路径，不得让用户首次启动才发现。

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
2. **WP-5102 迁移内核**：registry、checksum、事务、锁、verify、`schema_migrations`、未版本化 adoption。
3. **WP-5103 启动守卫与状态**：只读兼容检查、错误类型、健康/doctor 数据模型。
4. **WP-5104 备份/恢复**：SQLite 一致快照、配置/模型/元数据、manifest 校验、恢复命令。
5. **WP-5105 配置/数据/模型/插件版本**：config manifest、data manifest、model/plugin 兼容读取。
6. **WP-5106 CLI 与安装器**：`doctor`/`migrate`/`backup`，macOS 安装器新顺序，Linux/Windows 接线。
7. **WP-5108 官方 Agent Skill 分发**：`skill_version` 事实与 `plugin_api_version` 绑定校验、wheel/原生包内嵌只读技能、`millionaire skill install [--target PATH] [--json]`、`doctor`/`migrate check` 的 `SKILL_OUTDATED` 识别且不覆盖第三方技能。
7. **WP-5107 跨版本门禁**：v0.5 fixture、迁移集成测试、失败注入、发布文档。

## 9. Review 重点与待决策

1. 是否接受“应用启动绝不自动迁移”的强约束。
2. 备份默认范围是否只覆盖不可重建事实；完整数据是否必须显式 `--include-data`。
3. CE 升级支持范围是否承诺所有正式已发布版本，还是最近 N 个版本；迁移链本身仍覆盖所有版本。
4. 未版本化 v0.5 候选库是否提供受限 `adopt`，还是要求重新初始化。
5. 插件/模型 `api_version`/`format_version` 在 v0.5 是否写入 metadata，还是仅保留缺省 v1 兼容。
6. macOS 安装器失败时是否允许自动恢复备份；若备份包含大体积行情，是否改为恢复事实数据并保留旧布局。
