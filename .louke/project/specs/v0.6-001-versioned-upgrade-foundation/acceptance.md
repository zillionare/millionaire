# 版本化升级与存储演进 — 验收标准（Acceptance Criteria）

- **Spec ID**：`v0.6-001-versioned-upgrade-foundation`
- **状态**：`Draft for review`；以下 AC 为待实现合同，不是现有测试结果。
- **规范来源**：[主规格](spec.md)、[接口契约](interfaces.md)、[测试计划](test-plan.md)。
- **编号**：`AC-5101` ～ `AC-5121`。与 `v0.5-001` 的 `AC-5001`～`AC-5028` 不重叠。

## 1. 验收总表

| AC 编号 | 对应需求 | 验收判定标准 |
| --- | --- | --- |
| AC-5101 | FR-5101 | 全新安装/全新数据库完成后，`schema_migrations` 恰有 v1 基线记录，版本、名称、checksum、app_version 和 applied_at 完整；`PRAGMA user_version=1`；config manifest 与 data manifest 均为 v1。重复启动不重复插入或改写基线。 |
| AC-5102 | FR-5101 | 发布元数据、运行时 `get_runtime_version()`、安装包 VERSION、健康输出和文档中的发布版本一致；不存在同时宣称 v0.6 而安装包/健康接口仍返回 `0.3.1` 或其他旧版本号的发布产物。 |
| AC-5103 | FR-5102 / NFR-5101 | 一个成功迁移在同一事务中完成 DDL、数据回填、`schema_migrations` 记录和 `PRAGMA user_version` 更新；故意让 verify 或约束失败时，四项全部保持迁移前状态，无“数据已改但版本未记”或反之。 |
| AC-5104 | FR-5102 | 已应用迁移的源码/步骤 checksum 被篡改时，`migrate check` 和 `apply` 均以 `CHECKSUM_MISMATCH` 拒绝执行，不重跑该迁移，也不在旧库上继续启动。 |
| AC-5105 | FR-5102 / NFR-5101 | 两个进程同时执行 `migrate apply` 时，仅一个获得跨平台迁移锁；另一个返回 `LOCKED` 且不修改数据库。锁异常退出后可重新获取，不留下永久死锁。 |
| AC-5106 | FR-5103 | 数据库版本低于程序时，Web 服务启动被 `MIGRATION_REQUIRED` 阻断；业务页面/路由和后台任务均未启动，数据库未被写入；`doctor` 明确列出待执行迁移和下一步命令。 |
| AC-5107 | FR-5103 | 数据库版本高于程序时，服务以 `DATABASE_NEWER` 拒绝启动，不自动降级、不删除字段、不忽略未知表；诊断包含当前程序支持版本、数据版本和安全恢复路径。 |
| AC-5108 | FR-5103 | 未版本化数据库默认以 `UNVERSIONED_LEGACY` 拒绝；识别后明确“不支持从 v0.5 或更早版本升级”，不提供 adopt，不补写版本，不写入、不删除任何数据，也不当作空环境重新初始化；旧库字节和目录内容在检查前后保持不变。 |
| AC-5109 | FR-5102 / FR-5104 | 代表性非加法迁移通过：字段改名/复制回填/类型规范化/新必填字段回填后的数据与独立手算 oracle 一致；迁移后旧列若保留必须与新列保持一致，且 verify 能发现缺失行、空值和类型错误。 |
| AC-5110 | FR-5103 / FR-5104 / NFR-5103 | 配置迁移先产生备份，迁移后 `config_version` 递增；未知顶层字段保留并告警，关键字段无法识别时 fail-closed；`config_version` 高于程序支持版本时拒绝启动；密码、API key、token、session key 不出现在 manifest、日志、JSON 或异常文本中。 |
| AC-5111 | FR-5103 / FR-5105 | v0.6 全新数据目录建立 v1 manifest；账户/订单/成交/持仓/审计事实、用户策略/扩展和模型元数据被标记为需保留；派生缓存被标记为可失效；`data_layout_version` 高于程序支持版本时拒绝启动；迁移不得把行情原始数据原地破坏性重写，也不得把缓存当事实迁移。 |
| AC-5112 | FR-5105 | 不兼容模型 `model_format_version` 或不兼容插件 `plugin_api_version` 被明确拒绝/隔离并产生结构化诊断；单个坏插件不影响内置功能和其他插件；用户插件源码不被自动改写。 |
| AC-5113 | FR-5106 / NFR-5102 | 升级备份包含 SQLite 一致快照、配置、模型/扩展事实、配置的外部 `factor_dir`/`strategy_dir`（若存在）、数据 manifest 和 `backup_manifest.json`；manifest 哈希/文件列表可验证或明确标记未包含的外部目录；恢复到空环境后 `doctor` 通过且账户、订单、成交、持仓、模型引用和关键报告与备份时一致。 |
| AC-5114 | FR-5106 / NFR-5105 | 备份、迁移或恢复过程中模拟磁盘不足/写失败/损坏 manifest 时，安装器不切换新版本，不启动半迁移服务；错误包含失败阶段、备份路径和恢复结果，旧数据仍可读。 |
| AC-5115 | FR-5107 | `doctor`、`migrate check/apply`、`backup` 的 `--json` 输出稳定、可解析、无 NaN/Infinity/密钥；状态与退出码严格区分 `CURRENT`、`MIGRATION_REQUIRED`、`DATABASE_NEWER`、`CHECKSUM_MISMATCH`、`VERSION_TABLE_INCONSISTENT`、`UNVERSIONED_LEGACY`、`UNKNOWN`、`EMPTY`/`MISSING`、`LOCKED`、迁移成功和操作失败。 |
| AC-5116 | FR-5107 / NFR-5106 | 健康接口在保持 `status/pid/edition` 兼容的同时返回 app/db/config/data/model/plugin 版本和迁移状态；版本不匹配时 readiness 为 false；不泄露敏感值。 |
| AC-5117 | FR-5107 / NFR-5101 | macOS 安装器实际执行顺序为：暂存新版 → 只读 check → 停旧服务 → 锁 → 备份 → 迁移 → 切换 current → 启动 → 带版本的健康检查；日志/状态可证明迁移发生在启动新程序之前。失败时恢复备份、旧程序和旧服务。 |
| AC-5118 | FR-5108 | v0.6 冻结 fixture（v1 基线）可被当前迁移链升级；v0.6 首次发布前用测试专用后继迁移证明“v0.6 基线 → 新 schema”基础设施，测试迁移不得进入生产 registry，也不得把成品 v0.6 暴露成真实 v2；从第二个正式版本起，CI 必须同时验证“v0.6 → 当前”和“上一发布版 → 当前”；迁移后登录、账户事实、模型、插件和关键报告可读；同一安装包重复安装不计作跨版本升级证据。 |
| AC-5119 | FR-5107-A | 官方 `millionaire-factor-mining/SKILL.md`：仓库 `skills/` 与 `.github/skills/` 字节一致；frontmatter 的 `skill_version` 等于 `app_version`，`plugin_api_version` 兼容当前运行时；wheel 与原生安装包都内含只读技能；`VersionInfo`/`doctor --json`/健康输出暴露 `skill_version`。 |
| AC-5120 | FR-5107-A | `millionaire skill install [--target PATH] [--json]` 能把官方技能导出到指定 Agent 目录；重复导出同版本为 `UNCHANGED`，旧版本为 `UPDATED` 且带 `previous_skill_version`；目标目录中的其它第三方技能文件不被读取、覆盖或删除。 |
| AC-5121 | FR-5107-A | 外部 Agent 目录中的技能 `skill_version` 低于当前 `app_version` 或 `plugin_api_version` 低于 `PLUGIN_API_VERSION` 时，`doctor` / `migrate check` 输出 `SKILL_OUTDATED` 诊断和可执行的下一步命令；该诊断不影响 `ok`、不改变退出码、不阻断服务启动；安装器升级时不改写外部副本，只随 `current` 更新内嵌技能。 |

## 2. 阻断判定原则

- 任一 `AC-5101`～`AC-5121` 出现空测试、skip、xfail、仅测试 mock 自证、修改既有质量阈值、放宽迁移检查或删除失败注入，均视为未通过。
- `AC-5103`、`AC-5109`、`AC-5113` 的数据一致性必须使用独立手算/固定 fixture oracle，不得调用被测迁移函数生成期望值。
- `AC-5106`、`AC-5107`、`AC-5108`、`AC-5114` 必须使用真实数据库/文件系统临时目录和真实子进程/安装器路径；不能用纯内存布尔开关替代。
- `AC-5117` 必须同时有 Linux/macOS 安装脚本或等价可执行编排证据；Windows 使用同一迁移服务接线证据：Inno `windows.iss` 的 `PrepareToInstall` 必须先用暂存到 `{tmp}` 的**候选运行时** `quantide.service.windows_upgrade prepare` 对既有 WinSW 作业实际选用的 profile 做共享只读 `migrate check` 并按 `check_verdict` 判定，待迁移/不可证状态在退出托盘、停服务、复制任何文件前受控拒绝并记录真实迁前版本；绝不用仍安装的旧 `{app}` 运行时判断（旧运行时对 v1 报 `CURRENT`，后继运行时才报 `pending`），profile 根必须从既有 `millionaire-service.xml` 只读解析且恰有一个 config/一个 data，二者必须经既有 `paired_profile_id` 证明属于同一 `profile_id`（config 指向 A、data 指向 B 的交叉配对必须报 `PROFILE_AMBIGUOUS`，不得只查 config 放行），缺失/歧义/越界一律无副作用拒绝、不回退到固定 `commonappdata/config`；候选运行时必须以注册的 config+data 两根执行并回报其**实际解析**到的数据根（`app_state.app_home` 优先于同目录清单、再优先于环境），若与注册数据根不一致报 `PROFILE_DATA_MISMATCH` 而非另查一根放行；无已证明的候选运行时即拒绝升级，不允许旧运行时 `CURRENT` 授权覆盖。`ssPostInstall` 在 install/start 后用 `activate --service-xml` 走严格版本感知健康；`prepare` 必须在成功时写下本轮升级交接记录（已核验 config/data 根、`profile_id`、候选版本、预检 XML 摘要），`ssPostInstall` 重新注册时只能登记该记录授权的同一对根——当前 `millionaire-service.xml` 必须仍与预检字节一致且解析出同一对根，不得重读当前 XML 或信任无关 `QUANTIDE_*` 环境变量重新推导：预检后 XML 被换成另一套完整有效 profile、记录缺失/被删、或无关环境变量指向第三根，都必须在写配置/调用服务管理器前受控拒绝并保留原文件，不得把已预检升级当作全新安装覆盖；显式恢复流程使用独立的 recovery 授权而非环境变量，仅真正初装（无既有 XML 且无记录）才用默认根。在隔离前缀 + 假系统管理器 + 真实冻结 SQLite 上，`quantide.service.windows_migration` 必须复用与 POSIX 相同的核验备份（`create_profile_bundle`/`verify_profile_bundle`）、`apply_pending_migrations`、严格健康与 `installer_recovery.recover_profile`：迁移成功但新版严格健康失败（`health_new` 返回 false、抛错或超时均算失败）时，必须先对**已启动的新服务**发停止请求并核验结果——即使无保留旧运行时也不能跳过停止；停不下则准确报告 `service_stopped=false` 并阻断恢复，绝不能在拒绝信息里谎称“未启动任何服务”；停止确认后再把核验备份重建到受控新目标、证明其为真实迁前版本的 CURRENT 且业务行一致、注册该对根、旧版严格健康通过后才报恢复，恢复出的旧服务健康探测返回 false 或抛错/超时都必须按不健康处理并对其发停止请求，只有真实注入的服务管理接口确认停止才报 `service_stopped=true`，缺省/未提供 stop 接口时一律报 `false`（仍在运行），不得因缺 stop 接口而误报已停；迁移库留作证据不覆盖。旧运行时保全必须在停止旧服务与覆盖任何文件之前完成：把已安装 `runtime` 复制到受控 `previous-runtime`，且保全证明必须绑定**原运行时、复制物、执行器与确切版本**四者一致——先证明原运行时的执行器报告真实版本，再要求复制物经留在保全树内的执行器报告**完全相同**的版本（复制后丢失同级文件而改报其它版本即 `mismatch` 拒绝），执行器解析到保全树之外（如逃逸软链）也拒绝，缺失源、目标已存在、复制失败、无法执行或 `0.0.0` 占位版本都必须受控拒绝且只清理本轮确认创建的临时目标、绝不覆盖/删除既有目标，保不住旧版本时整条迁移在 `preserve` 阶段拒绝、不停止/不备份/不写入；保全成功后必须把**保全的旧执行器**交给恢复路径（以它安装/启动旧服务并以其严格健康为准），无保全运行时则恢复受控拒绝而非用错误执行器；保全/恢复执行器必须在**中性工作目录、隔离环境**（不继承 checkout 的 `PYTHONPATH`/`PYTHONHOME`/用户 site，`PYTHONPATH` 仅指向运行时自身根）中实际从保全 runtime 加载 `quantide` 模块并证明模块来源落在保全树内、能执行恢复所需只读 CLI，绝不允许借用 checkout、开发 venv 或主机上同号的新版模块（缺旧应用但主机版本同号也必须拒绝）。Inno 安装器在具备可验证保全/恢复前保持 pending 升级拒绝。apply 必须保留 `ApplyRefused` 的真实结构化事实（`from_version`/`stored_version`/`applied`/`backup_verified`/失败阶段），据此区分“部分提交”（已提交若干步、磁盘停在中途版本，绝不声称 v1 未动）与“完整回滚/未提交”，两者都不得安装或启动任何服务；有失败/部分提交的恢复不得返回安装成功。注册失败/恢复健康失败/无保留旧运行时都必须是受控拒绝，不得谎报已恢复；CURRENT profile 为无副作用 no-op（不停服务、不写备份）。原生 Windows 不保留独立旧运行时，故实际安装器仍把 `MIGRATION_REQUIRED` 作为受控拒绝而非完整原地迁移支持，本切片只证明共享编排在隔离前缀上的红绿；darwin 上以真实模板文本 + 真实 helper + 两个不同版本临时运行时 + 冻结 SQLite 证明模板→helper 接线、旧/新判定差异、prepare→重新注册的同对根保留（含 XML 换 B、无关环境变量指向 B 两个反例）与备份→apply→健康→恢复编排（含健康 false/抛错后停新服务、停不下阻断、部分提交保留真实事实），不能替代原生 Windows 服务账户 ACL、文件锁/迁移锁与注册表生命周期证据。
- 任何“备份文件存在但没有验证可恢复”的测试不算通过。
- `AC-5119`、`AC-5120`、`AC-5121` 必须真实读写文件系统临时目录与 CLI 入口（允许在测试进程内直接调用命令函数，但不得只比较字符串常量）；`skill install` 的第三方技能保护必须用同目录下真实存在的其它技能文件验证。

## 3. 与旧验收的关系

- `v0.5-001` 的 `AC-5001`～`AC-5028` 继续有效，本规格不得通过改写旧验收或删除旧测试来换取升级功能通过。
- 若升级守卫会让旧开发库无法启动，必须新增显式的 `UNVERSIONED_LEGACY` 拒绝测试；不得通过关闭守卫来保持旧测试绿色，也不得提供 adoption 或补写版本。
- 健康接口新增字段必须向后兼容现有 Web/控制器消费方；旧字段语义不得改变。

## 4. Review 关注点

1. `AC-5108` 已按维护者定案关闭 adoption：旧库统一只读拒绝并保持原样；Review 只需确认诊断文案与人工迁移路径足够清晰。
2. `AC-5113` 的备份范围是否足以恢复账户事实；是否必须包含用户策略/扩展的完整目录。
3. `AC-5117` 是否要求安装器自动恢复数据备份，还是失败时只保证旧数据未被破坏并给出人工恢复命令。
4. `AC-5115` 的退出码是否沿用现有 CLI 的 0/2/3/4 语义，还是为 migrate 单独定义 5/6。
