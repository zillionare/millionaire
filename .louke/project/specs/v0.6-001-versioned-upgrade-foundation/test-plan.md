# 版本化升级与存储演进 — 测试与门禁计划（Test Plan）

- **Spec ID**：`v0.6-001-versioned-upgrade-foundation`
- **状态**：`Draft for review`。节点名为建议落点，实施时冻结为精确 `file::test` 并绑定 AC。
- **关联**：[主规格](spec.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)。

## 1. 测试原则

1. 不用被测迁移函数生成期望值；数据正确性由独立手算或冻结 fixture oracle 证明。
2. 不用内存布尔开关替代真实 SQLite、文件系统、子进程和安装器编排。
3. 不引入 skip/xfail 处理平台差异；Windows/macOS/Linux 使用真实分支或明确独立节点。
4. 所有运行产物、数据库、备份、日志和覆盖率写入 `scripts.artifact_paths` 指定的源码树外目录。
5. 迁移失败测试必须验证“数据 + 版本记录 + 配置文件 + 服务状态”全部符合预期，不能只断言抛出异常。
6. 跨版本测试必须使用已发布/冻结 fixture 或旧安装包；“同一安装包重复安装”不构成升级证据。

## 2. 测试分层

| 层次 | 位置与约束 | 目标 |
| --- | --- | --- |
| **L0 冻结 fixture oracle** | `tests/assets/upgrade/v0_6/`，提交只读 fixture；测试先复制到 `tmp_path` | 提供 v0.6 的数据库、配置、最小账户/订单/成交/持仓、模型 metadata、数据 manifest 和最小 Parquet；验证迁移前后事实不丢失 |
| **L1 迁移内核单测** | `tests/unit/quantide/data/test_schema_migrations.py` | registry 顺序、checksum、事务、`user_version`、锁、verify、失败回滚、测试专用 v1→v2 迁移 |
| **L2 兼容守卫/配置/备份单测** | `tests/unit/quantide/data/test_schema_guard.py`、`tests/unit/quantide/data/test_storage_manifests.py`、`tests/unit/quantide/data/test_production_profile.py`、`tests/unit/quantide/data/test_profile_initialize.py`、`tests/unit/quantide/data/test_data_home_pairing.py`、`tests/unit/quantide/data/test_profile_backup.py`、`tests/unit/quantide/data/test_backup_inventory.py`、`tests/unit/quantide/data/test_market_data_inventory.py`、`tests/unit/quantide/data/test_user_staging.py`、`tests/unit/quantide/data/test_backup_bundle.py`、`tests/unit/quantide/data/test_restore_drill.py`、`tests/unit/quantide/data/test_restore_preflight.py`、`tests/unit/quantide/data/test_backup_activity.py`、`tests/unit/quantide/service/test_backup_cli.py`、`tests/unit/quantide/service/test_init_wizard_data_home_pairing.py`、`tests/unit/quantide/test_startup_storage.py`、`tests/unit/quantide/config/test_config_migrations.py`、`tests/unit/quantide/service/test_upgrade_backup.py` | CURRENT/MIGRATION_REQUIRED/DATABASE_NEWER/UNVERSIONED_LEGACY/VERSION_TABLE_INCONSISTENT/EMPTY/MISSING/UNKNOWN/CHECKSUM/LOCKED、配置未知字段、敏感信息、SQLite backup API、manifest 校验、完整 profile 只读检查、同目录与分离目录全新 v1 初始化、幂等/拒绝/失败阶段、真实双进程互斥与共享 data home 竞争、清单 `profile_id` 配对与跨 profile 交叉拒绝、新装首次保存外部数据根配对/同路径幂等/旧目录与他人清单/符号链接/嵌套/源码树拒绝/发布失败不改旧 `app_home` 且不覆盖目标文件、真实 Web 启动前拒绝 legacy/较新版/半成品/配对不符/未合并 WAL/未知非空目录且零写入、真实 subprocess 导入页面模块前不写 session key、持锁时 `LOCKED` 零等待、CURRENT 无 DDL 打开、live connection 复用必须重新得到真实 CURRENT（预先 `db.init` 旧库、已打开后清单损坏均拒绝） |
| **L3 数据/模型/插件兼容** | `tests/unit/quantide/data/test_data_manifest.py`、`tests/unit/quantide/service/test_model_format_version.py`、`tests/unit/quantide/factors/test_plugin_api_version.py`、`tests/unit/quantide/test_skill_package.py` | 事实/缓存分级、manifest 原子切换、旧模型拒绝、插件隔离、单坏插件不影响服务；官方技能两份一致、frontmatter 版本与插件契约绑定 |
| **L4 CLI/健康/安装器编排** | `tests/unit/quantide/test_upgrade_cli.py`、`tests/unit/quantide/service/test_backup_cli.py`、`tests/unit/quantide/service/test_health.py`、`tests/unit/quantide/service/test_health_acceptance.py`、`tests/unit/test_install_health_consumers.py`、`tests/e2e/web/test_health_readiness.py`、`tests/e2e/test_v06_upgrade_foundation.py`、`tests/e2e/web/test_init_wizard_data_home.py` | JSON 信封、退出码、health 版本字段与 readiness/兼容状态语义、严格安装健康判定与真实 loopback 消费者、真实子进程 migrate/backup、安装器顺序与失败恢复、真实 Web 表单首次选择外部数据根后清单配对与持久化、同路径重复保存清单字节稳定、关闭 SQLite 后子进程冷启动通过启动守卫 |
| **L5 跨版本与发布门禁** | `tests/quality/test_upgrade_contract.py`、`scripts/verify_installer.py` 升级路径 | v0.6 fixture→当前、上一发布版→当前、安装器成功/失败、质量/布局/文档 |

## 3. 冻结 fixture 设计

### 3.1 `tests/assets/upgrade/v0_6/`

建议内容：

```text
v0_6/
├── README.md
├── fixture_manifest.json
├── config/
│   ├── quantide.db
│   ├── config_manifest.json
│   ├── models/<one-model>/...
│   └── extensions/...
└── data/
    ├── data_manifest.json
    └── data/calendar.parquet / 最小日线
```

要求：

- 不含真实用户、真实 token、真实 API key 或生产账户数据。
- 含至少 2 个订单、2 个成交、2 个持仓、1 个组合、1 个模型 metadata、1 个外部因子登记和 1 个策略配置。
- `fixture_manifest.json` 记录生成脚本、生成时间、所有文件 SHA-256、schema/config/data 版本。
- fixture 生成使用固定随机种子；测试只复制，不修改原 fixture。
- v0.6 发布时冻结；之后不得用当前代码重新生成同一版本 fixture 掩盖格式变化。
- v0.6 不生成 v0.5 升级夹具；v0.5 及更早版本由 `UNVERSIONED_LEGACY` 只读拒绝测试覆盖。

### 3.2 测试专用迁移链

在测试代码中注册仅用于门禁的迁移：

- `v1 → v2`：字段改名/复制回填 + 新必填字段回填；
- `v2 → v3`：配置字段重命名 + 未知字段保留；
- 一个故意失败的 `v3 → v4`，用于验证事务回滚和安装器恢复。

测试专用迁移不得进入生产 registry，也不得写入发布包。

## 4. 核心测试矩阵

| 场景 | 输入 | 期望 |
| --- | --- | --- |
| 全新安装 | 空 config/data | 建 v1 基线；`doctor` 为 CURRENT；重复启动幂等 |
| 当前库启动 | v1 fixture | 无写迁移；业务启动；健康 `readiness=true`、`status=ok`，真实版本字段与 `migration.state=CURRENT`，请求不改 profile 文件 |
| 首次安装 | 空 config/data | 创建后严格复查为 `CURRENT`；健康 `200/ok`、`readiness=true`、`business_ready=false`，向导仍可进入；不得用创建前 `MISSING` 冒充 |
| 健康降级/未核验 | 运行时启动失败、缺快照、checksum 未校验或版本不匹配 | `503`；`status=degraded/blocked`、`readiness=false`；未核验时 `migration.state=UNKNOWN`、版本为 `null`；较新 config/data/db 分别给 `CONFIG_NEWER`/`DATA_LAYOUT_NEWER`/`DATABASE_NEWER`，不误报 `CURRENT`；不回显 `startup_error` 原文或路径 |
| 安装验收消费者 | 旧 `status=ok`、缺 readiness、错版本、非 CURRENT、重启 PID 未变 | 严格模式全部拒绝且只输出固定原因码；显式 `--legacy-status-only` 才保留旧行为；预期版本来自程序/产物，不取自响应 |
| 停服冷快照 | 仓外 v1 数据库（无 sidecar）到新建外部目标；已有目标、未版本化/空/缺失来源、任一 sidecar、源码树或 symlink 别名目标、注入快照/发布失败 | 成功快照可读且版本/结构/手写事实一致，源文件字节与目录不变，POSIX 文件 `0600`；其余 fail-closed、stage 明确、无最终产物且不修改既有文件；不覆盖 config/data/user、不支持联机/WAL |
| 单库备份清单 | 已发布快照 + 固定 `config/quantide.db`；既有清单、篡改一个字节、缺件、错误大小/摘要、重复/越界/绝对/反斜杠路径、symlink、坏 JSON、超前版本、声明为完整备份、注入发布失败 | 清单只在快照复验通过后原子不覆盖发布且 POSIX `0600`；成功校验只读、真实重哈希并复验 v1 结构，文件字节不变；全部异常 fail-closed、stage 明确、不留下清单；`complete_backup=false`、config/data/user_files 未包含，不能当作完整恢复或 `apply` 的合格备份 |
| 三文件 profile 备份目录 | 停服、配对 `CURRENT` 的 v1 config/data 根 + 全新仓外目标；错误配对、清单缺件/篡改、来源变化或 sidecar、已有/嵌套/源码树/symlink 目标、注入快照/发布/复验失败、竞争中他人文件 | 只含 `config/quantide.db`、`config/config_manifest.json`、`data_manifest.json` 三份冻结相对路径，实际字节与 SHA-256 逐项核验，SQLite 快照可读且事实一致；源三文件字节不变，备份目录只读可验，POSIX 目录 `0700`/文件 `0600`；`complete_backup=false`、`restore_ready=false`，配置 JSON/行情/用户文件均显式未包含；失败只清理本次独占新建的文件，完成清单最后发布且从不覆盖或删除他人文件 |
| 候选 profile 包组装/离线校验 | 停服、配对 `CURRENT` 的 v1 profile；账户行、模型/扩展二进制、外部 workspace、共享 workspace、空树、known exclusions、真实 `skill install` 后的 `skill-targets.json`（含第三方兄弟技能）；已存在/工作区内/源码树内/相对目标；源用户文件或数据库在两阶段间变化；注入发布失败；缺件、多件、顶/嵌多余文件、用户文件单字节改、核心库单字节改、清单错误字段/哈希/版本/限制/跨目录声明、包内链接、非可移植用户路径（问号、设备保留名、尾点/尾空格、反斜线/冒号、大小写重复、目录前缀别名、文件-目录别名） | 仅通过可信入口从 config/data/destination 组装，core+user 双方精确文件集合与角色/来源/字节/SHA-256 一致；数据库项为 SQLite 快照哈希并区别于来源原字节；源在两阶段间变化时不发布清单并清理；目标从首次写入不与来源/工作区/源码树重叠、已存在零写入；失败只清理可证明归属产物、保留外来内容、无成功标记；`verify_profile_bundle` 仅凭包根离线重放 core 配对与精确集合校验，读内容前先按与 writer 相同的可移植路径规则拒绝 writer 不可能发出的用户路径（不依赖主机文件系统），拒绝缺件/多件/链接/跨目录/错误字段/篡改；`skill-targets.json` 不复制、其列出的 Agent 绝对路径不进入清单/摘要，离线校验接受该合法受控排除；诊断不含绝对源路径、秘密、用户数据；`complete_backup=false`、`restore_ready=false` |
| 内部候选包恢复演练 | 已严格校验的停服候选包 + 显式仓外全新私有沙箱；账户/订单行、模型二进制、外部因子/策略与 0 字节文件；分离非共享 profile；原 profile 与全部外部目录移走；同一包恢复两个沙箱；空 `factor_dir`/`strategy_dir`、空 `app_home`；空目录限制；真实同目录 config==data profile（手写账户/订单/成交/持仓/资产/组合/策略/报告/同步任务、模型引用、本地+外部 workspace、默认行情标记、空 app_home）；共享空/非空外部工作区（factor 保留方、strategy `duplicate_source`、同名 `_local` 留存）、仅改包级 JSON 的共享去声明组合反例、伪造/矛盾去重信息、设置不一致；重复角色、未实现布局；沙箱已存在、与包重叠、源码树内、相对、父路径用户 symlink；篡改包；注入中途失败、首次 `_write_all` ENOSPC、中途外来替换、缺失数据库；双默认留空、双外部含同名本地留存、双显式默认、正反混合、显式空外部根、显式空本地默认根、缺布局事实、布局事实与设置/角色矛盾、旧候选包格式 | 仅从包恢复：按根布局在沙箱内新建单一 `profile/` 根（同目录）或 config/data 两个根（分离）及工作区，SQLite 快照与两份原始配对清单一致，用户事实按受控角色映射到沙箱；候选包格式版本 3 携带每工作区受控布局事实与受控 profile 根布局事实（same_directory/separate），`verify_profile_bundle` 在 core/快照校验后只读包内快照设置，用与恢复相同的纯规则与空/非空/相等设置、角色/文件布局和共享证据互证，仅改 JSON 的重标在验包阶段即拒绝且不泄露路径；工作区按事实分别决策（空值留空并指向沙箱 `config/<name>`、显式本地指向沙箱 `config/<name>`、显式外部指向沙箱 `<name>` 且保留 `_local` 副本），空外部与空显式本地根也重建为实际存在的有效根，共享仅在受控去重证据、factor 保留方、两项设置非空且字面相等时恢复为一个沙箱 `factors` 活跃根，反向要求已核验 SQLite 两项非空相等时必须有共享声明，事实缺失或矛盾一律受控拒绝，否则 layout 拒绝；空共享根重建空活跃根，`_local` 留存不挤占活跃目录，两项都空仍为两个隐式默认，不同原始字符串不视为等价别名、冲突或无法证实受控拒绝；回读恢复 DB 实际设置并从这些有效目录核验业务文件；`require_current_profile` 对实际沙箱目标为 `CURRENT` 且 `profile_id` 配对保留；同一包两次恢复均成功且 `profile_id` 相同；同目录恢复 config==data==沙箱 `profile/`，空 `app_home` 由同目录 data 清单定位，启动守卫/doctor 严格 `CURRENT` 且不落到默认/环境行情目录；默认行情不复制；来源/包不变、已有目标零写；空目录限制保留；沙箱写入前按字面拒绝相对、`..`、父链用户 symlink（仅允许受信平台前缀祖先）、已存在、与包重叠、源码树内且零写入；打开/复核/重定位 SQLite 前重新核对本次目录链与 fd 身份，缺失库不静默重建；ENOSPC 等首次写入失败受控且只清理本轮可证明归属产物，外来替换/新增保留、不删仓外真实文件；`complete_backup=false`、`restore_ready=false` |
| 恢复预检与允许/拒绝契约 | 已严格校验的同目录/分离候选包（含外部与共享工作区）；显式仓外 config/data/workspace 目标；缺失/空目录、活动实例锁、不可判定锁、祖先 symlink、相对/`..`/源码树目标、config-data 重叠、外部重定位根重叠/未使用、候选包损坏/版本超前、目标为同 profile/不同 profile/仅 `.session-key`/未知内容/链接；默认行情目录 | `plan_restore`/`plan_rehearsal` 只读，零创建/零改写，计划从 `verify_profile_bundle` 与既有工作区规则生成；同目录映射单一根、分离映射两个根、外部/共享映射显式重定位根且设置值已重定位；非空 `app_home` 重定位到目标 data 根；目标根显式、仓外、无 `..`/用户 symlink，根不重叠；活动/初始化/迁移/UNKNOWN、未使用重定位根、损坏/不兼容、重叠、祖先链接、不同 profile、含秘密/未知内容全部在首次写入前受控拒绝并给出稳定 code；同 profile 目标也不得报告可覆盖；演练沙箱已存在/父目录缺失与既有演练入口同样拒绝；显式与配置默认行情根都不包含/不写入/不删除且字节不变；`complete_backup=false`、`restore_ready=false`、`rehearsal_only=true`；候选包字节不变 |
| 演练选择标记原子切换、发布标记身份回执、同进程回滚、创建回执、槽位签发与布局门禁 | 仓外新建私有演练根 + 进程内签发 token/槽位；两个真实候选包经恢复 drill 恢复的同目录 `CURRENT` 槽位（不同订单行）；真实空/非空外部因子/策略包、分离包、共享包；恢复交接点同字节新 inode 替换（回执发布前后）；复制槽位/同名替换/内部 profile 被换/回执后未签发；切换后校验 seam、replace 后 fsync 未确认 seam、旧槽核验 seam 各一例同字节新 inode 标记替换；诊断读取的 symlink/FIFO/超限/无回执隔离；切换后校验失败、replace 后目录 fsync 失败（一次性与持续）、回滚写失败、回滚 fsync 失败、回滚后重读不一致、无旧选择、外来标记、旧槽被替换、根被替换、旧目标业务行被改；整树复制、伪造句柄、替换根、祖先链接、外部进程持锁、跨进程崩溃 | `create_rehearsal_root` 只建唯一私有根；恢复回执核对后才签发；`select_rehearsal_slot` 在独占锁内原子发布并校验，发布回执由实际临时描述符 `fstat` 生成；switch 校验与回滚只认该回执，同字节新 inode/复制 JSON/事后 lstat 都拒绝为 `marker_replaced`，fsync 未确认时回执仍保留；切换前失败报 `marker_write_failed` 保留旧标记；切换后失败自动回滚旧选择并重读旧标记/旧 `orders`，confirmed 才报 `switch_rolled_back`，持久性未确认报 `rollback_durability_unconfirmed`，发布失败报 `rollback_failed`，重读不一致报 `rollback_uncertain`，无旧选择/外来标记/根或槽位被替换/旧目标不可验报 `rollback_refused` 并保留现场（含被移走标记与外来字节）；回滚在旧槽核验及临时回滚文件写/fsync 后、replace 前做最终根与预期回执检查，失败不覆盖当前标记、只清有凭据临时文件并报 `rollback_refused`/`unknown`（最后一次检查，非原子 CAS）；`actual_slot` 只从有归属的有界普通文件读取，链接/特殊文件/外来内容返回 `unknown`；正常切换/切回不变；候选包、未选中槽位、被移走/替换目录与旧业务行字节不变；候选两标志保持 false |
| 跨进程崩溃只读判定、阶段记录原语 | 两个真实隔离子进程各自建立私有演练根、两个真实候选包恢复的 `CURRENT` 槽位，并分别死在“临时文件已写、replace 前”和“replace 成功、目录 fsync 前”；可选阶段记录；新进程只读观察同一根；外来 marker symlink、slot symlink、缺失 marker、marker 指向不存在槽位、另一进程持锁、整树复制、从磁盘 owner JSON 重建句柄；根本身用户 symlink、用户祖先 symlink、受信平台别名祖先；marker 与 `.slot.json` 同改假 ID 而真实清单不改 | 两个 seam 的退出码与磁盘标记事实可区分：replace 前旧标记/旧槽数据不变且遗留 `.selection.json.*.tmp`，replace 后可读新标记但不得视为持久证据；`assess_crashed_cutover` 先校验字面根与祖先链，根/用户祖先为链接时返回 `marker_state=unread`、不读链接目标的 marker/slot/orders、不探锁、链接与目标树不变，平台别名与复制真实目录仍可观察；固定 `verdict=needs_review`、`authorizes_switch=false`，报告 marker 形态、真实 profile、每槽 `CURRENT` 与真实 `orders`、锁可重获、遗留临时文件和阶段记录；槽位 ID 取自严格配对的真实 config/data 清单，`.slot.json` 假 ID 仅作为 `metadata_profile_id` 并报 `slot_metadata_profile_mismatch:<slot>`，marker 假 ID 报 `marker_profile_mismatch`，真实清单不被改写；不创建/覆盖/删除文件、不清外来 marker/slot 链接、不 unlink 已存在锁；owner JSON/`.slot.json`/复制树不得重建进程内凭据，新进程选择被拒 `root_replaced`；阶段记录只作诊断，写失败无部分/临时文件，目录 fsync 未确认时仍可读但不授权，进程退出不证明断电语义 |
| 非核心用户文件受控暂存 | 停服、配对 `CURRENT` 的 v1 profile；默认/外部用户目录、模型/扩展二进制、配置事实、共享 workspace、混合树/空树根、known exclusions、unresolved 计划、已存在/工作区内/源码树内/相对/`..` 目标、Windows 歧义相对路径（`<>:"\|?*`、`COM¹`/`LPT²`、`COM1.model`、尾部点/空格）、注入复制失败、根/中间目录被目录或链接替换、成功重检期间根被移走替换/加入未计划文件/目标链接/目标内容被改/同字节新 inode 替换、规划后同字节新 inode 替换/改动/新增/删除、不可读来源、不匹配配对 | 仅复制非核心普通文件，核心三文件/行情/缓存/日志/密钥/锁/sidecar 不复制；写入前拒绝任何 unresolved 与不安全/已存在目标且零写入；暂存文件字节/sha256 与计划一致且写后可独立重读；来源以实际描述符 dev/inode/size/mtime 绑定，同字节新 inode 替换被拒绝；成功后重新生成 inventory，来源删除/替换/新增纳入内容不默默成功；目标从记录根到叶逐段核对类型 + dev/inode，任一祖先缺失/链接/身份不符即停止写入、重读与清理；来源复核通过后、返回成功前目标树终检要求目录/文件集合与计划精确相符、期望文件 fd 归属/字节/SHA-256 匹配，计划外项只拒绝不读取不移除；失败只清理祖先链可证明归属的文件/目录，不碰源或既有/并发文件，不留下可误认成完整备份的清单；共享 workspace 只暂存一次，任何省略的空目录（含空树根）都以限制返回；公开摘要不含绝对源路径或机密；`complete_backup=false`、`restore_ready=false` |
| 离线恢复到全新空目录 CLI | 真实分离/同目录 v1 profile 经真实 `backup` 发布候选包后移走来源；显式仓外尚不存在目标、已存在目标、源码树内目标、缺失包、篡改包、缺 `--bundle`/`--target`；真实 `python -m quantide.cli` 子进程与隔离 HOME/cwd | `restore --bundle PATH --target PATH` 只从包字节严格复验后重建；成功输出 `RESTORED`、`scope=profile_bundle_restore`、新 config/data home、`profile_id`、工作区与排除项，独立读取的账户/订单/成交/持仓/资产、模型与因子字节与来源一致，生产 inspector 与启动守卫均为 `CURRENT`；候选包与已移走来源字节不变；已存在/源码树内/重叠/同 profile 目标以 `2` 拒绝且原内容不变，缺失包 `2`，篡改包 `4` 且不创建目标；`complete_backup=false`、`restore_ready=false`、`replaced_existing_profile=false` 保持；文本输出不回显源路径；不覆盖既有 profile、不提供回滚 |
| 备份停止前置条件与候选包 CLI | 真实 v1 profile；缺失/已有/被持有的实例锁、初始化锁（分离 data 根另探一处）、迁移锁；链接/非普通/不可读锁路径；创建后源目录字节快照；缺 `--output`、缺 `--output` 且 profile 缺失、`--include-data`、已存在/重叠/源码树内/`..`/用户祖先 symlink 目标、损坏来源、活动服务/初始化锁、原目录移走后验包、单字节篡改；真实 `python -m quantide.cli` 子进程在隔离 cwd/HOME/TMPDIR 下运行 | 只读探测不创建缺失锁、不等待、不抢占、不截断/改写已有锁；被持有即 `RUNNING`/`INITIALIZING`/`MIGRATING`，不可分类即 `UNKNOWN`，都不当作已停止；`exclusive_profile` 零等待持有初始化锁并让启动守卫拒绝新服务，缺失锁不创建、已有锁字节不变、`filelock` 删除初始化锁时创建并删除同名空脚手架使源目录字节一致；`backup --output` 只在创建与独立只读验包都成功时报告已验证候选包，JSON 固定 `complete_backup=false`/`restore_ready=false` 并列出排除/限制，不回显源路径/账户/密钥；缺 `--output` 在读取来源前以 `2` 拒绝（`MISSING_OUTPUT`），优先于 profile 解析，诊断说明 cwd/系统临时目录不是持久备份位置并给出显式示例，真实子进程的 cwd/HOME/TMPDIR 前后为空；`--include-data` 在任何写入前以 `2` 拒绝；已存在/重叠/源码树内/`..`/用户祖先 symlink 目标零写入；损坏来源以 `4` 拒绝且不误报 `VERIFIED`；活动锁以 `5` 拒绝且零写入；`backup verify` 在原 profile 移走后仍通过并能发现篡改；文本与 JSON 契约一致 |
| 显式 include-data 只读行情清单 | 真实配对 `CURRENT` v1 profile（同根/分离根）；`data/` 下的 `DATA_STORES` 已知 store、空行情、缺失 store、store 错类型/缺失文件/缺失目录、未知根内容、未知结构目录、store 锁、树内 `.session-key`/`skill-targets.json`、FIFO、store/树内 symlink、`data/` symlink、外部 workspace 与 store 重叠、已 claim 的 store；损坏 data manifest | 默认 `plan_profile_inventory` 清单与 `market_data={included:false}`、`complete_backup=false`/`restore_ready=false` 不变；显式 `include_data=True` 时只读枚举 `data_home/data`，逐 store 给出 `present/missing/duplicate/unresolved`，项目路径/字节/SHA-256 来自真实文件但摘要不含绝对路径、内容或密钥；同目录 profile 只规划 `data/` 并在 `deduplicated` 报告核心文件与本地工作区，不重复；已知锁排除，秘密与登记不打开即排除；symlink/特殊文件/不可读/未知内容/资产重叠零跟随、零写入并记 `unresolved`；空行情/缺失 store 为 `missing` 且不报错；损坏 profile 在扫描前拒绝；源目录字节前后不变 |
| 只读文件清单计划 | 停服、配对 `CURRENT` 的 v1 profile；默认/自定义外部 `factor_dir`/`strategy_dir`、空值、显式指向默认路径、相对/缺失/symlink/循环 symlink/祖先 symlink（含 `..` 绕行）/不可达前缀（缺失中间段、普通文件前缀）/重叠/不可读路径、`~` 账户无法解析、路径中 NUL、配置事实与可重建缓存、FIFO 等特殊文件、顶层目录枚举失败、外部根互相嵌套（两方向）、`requirements.lock`/`*-wal` 名字歧义、树内 `.session-key`、同目录行情子目录、未知配置内容、真实 `skill install` 写入的 `skill-targets.json`（含缺失、同名目录/链接/特殊文件、外部同名文件、相似后缀）、两个独立 profile | 不写/不删/不 checkpoint 源，源目录字节前后不变；默认与外部路径只从被检查 profile 取得且不串另一 profile；缺失默认目录允许，但存在却为普通文件/损坏或循环 symlink/祖先 symlink/不可读/无法解析/NUL/非法时受控 `unresolved` 且不裸抛；不可达前缀立即 `unreachable_prefix` 受控 unresolved，不 canonicalize 到其他目录，`..` 不吞掉链接检查；根级平台别名（仅实际 `/tmp`/`/var`/`/etc`/`/home`）兼容而更深用户 symlink 与最终组件链接拒绝，正确 canonical 外部目录仍可计划；事实项与核心三文件按稳定去重相对布局列出；特殊文件不打开不阻塞、目录枚举失败也受控；日志/缓存/明确锁/已知凭据按受控原因排除，但用户树 `requirements.lock` 纳入、`*-wal` 名字歧义记 `unresolved`；`skill-targets.json` 仅在确为普通文件时按 `skill_targets`/`local_target_registry` 排除，不读取/遍历其列出的 Agent 路径、不按相似后缀或外部同名文件排除，同名目录/链接/特殊文件仍 `unresolved`，缺失正常；嵌套外部根不重复计划；精确同源去重有解释；行情默认不纳入；相同输入计划顺序稳定，公开摘要不含绝对路径或机密；`complete_backup=false`、`restore_ready=false` |
| 需要迁移 | v1 fixture + 测试 v2 | `migrate check` 返回 `MIGRATION_REQUIRED`/退出 3；启动被阻断；数据库未改 |
| 已迁移 | apply 成功后 | `user_version`/迁移表一致；verify 通过；业务可读账户事实 |
| 数据库更新 | fixture 写入 v99 | `DATABASE_NEWER`/退出 4；不启动业务，不降级 |
| 配置/数据布局更新 | config/data manifest 写入 v99 | 拒绝启动，提示安装匹配程序或恢复备份；不自动改写 |
| checksum 篡改 | 已应用迁移变更 | `CHECKSUM_MISMATCH`/退出 4；不重跑，不写库 |
| 未版本化库 | 无迁移表但有数据 | `UNVERSIONED_LEGACY`；不提供 adopt；检查前后数据库字节与目录内容不变 |
| 部分 profile | 只有部分 profile/配置文件 | `UNKNOWN`；不得判为空环境或 `CURRENT`；不写盘 |
| 版本表不一致 | `schema_migrations` 与 `user_version` 不一致 | `VERSION_TABLE_INCONSISTENT`/退出 4；不自动修复 |
| 空库候选 | 0 字节或不存在文件 | `EMPTY`/`MISSING`；只允许全新初始化，不冒充 `CURRENT` |
| 并发生成 | 两进程 apply | 一个成功，一个 `LOCKED`；数据库仅执行一次 |
| 迁移中途失败 | 测试 v3→v4 在写入后抛错 | DDL/数据/记录/user_version 全回滚；备份可恢复 |
| 备份磁盘失败 | 写入目标不可写/模拟 ENOSPC | 不切换版本；旧服务仍可启动；错误含阶段/路径 |
| 恢复损坏备份 | 篡改 manifest/hash | 拒绝恢复；原数据不变 |
| 配置迁移 | 旧 config + 未知字段 | 已知字段迁移，未知字段保留，版本递增，密钥不泄露 |
| 插件 API 高版本 | 插件 `api_version=99` | 标记 INCOMPATIBLE，跳过且不影响内置因子/其他插件 |
| 模型格式高版本 | model_format_version=99 | 拒绝加载，不静默解释；运行中 Paper 状态不变 |
| 安装器成功 | 旧服务 + v1 数据 + 测试 v2 | check→stop→backup→apply→swap→start→health 顺序正确；升级后事实一致 |
| 安装器失败 | apply 失败 | 不切换 current；停止新服务；恢复备份；旧服务启动；失败诊断完整 |
| v0.6→当前 | `tests/assets/upgrade/v06_v1_baseline/` 冻结、脱敏、可复现的真实 v1 profile（`quantide.db` + 两份配对清单 + 因子/模型/报告事实 + `expected.json` 独立预期），每例先拷到 `tmp_path`；测试侧 `v1→v2` 非加法迁移（改名/回填/类型规范化/新必填列 + 索引） | 冻结物字节与 `expected.json` 哈希一致，构建脚本可重新生成同字节；生产 registry 仍仅 v1 且无 v2；`plan_migrations` 只读列出 v2、`apply_migrations` 真实执行后 `schema_migrations` 保留 v1 并追加 v2、`user_version=2`；非加法结果与独立 oracle 一致；升级后经生产读取路径核对账户（登录）、订单/成交/持仓/资产、组合、模型 `load_ref`、外部因子发现、关键报告与徽章可读；v2 失败时四部分全回滚且 v1 业务行不变；v0.6 生产守卫对 v2 库报 `DATABASE_NEWER`；运行不修改提交的冻结物 |
| 上一发布版→当前 | 已发布 fixture/安装包（第二个版本起） | 直接升级成功；不是同一产物重复安装 |

## 5. 失败注入清单

必须覆盖以下真实失败，不允许只用 mock：

1. 迁移 `apply` 写入后抛异常。
2. `verify` 发现少行/空值/类型错误。
3. checksum 不一致。
4. 迁移锁已被其他进程持有。
5. 备份目录无写权限。
6. 备份 manifest 文件缺失/哈希不符。
7. 恢复时数据库文件损坏。
8. 迁移中磁盘空间不足（可用小型临时挂载或注入写异常）。
9. 安装器在备份后、切换前失败。
10. 安装器在切换后、健康检查前失败。
11. 旧程序启动后面对新数据库（必须拒绝）。
12. 服务重启时迁移锁/临时文件残留（必须可恢复）。

## 6. 必须杀死的关键变异（L4）

在 `quantide.audit.mutations` 中新增，具体节点实施时绑定：

- `MUT-5101` 跳过 `schema_migrations` 记录但仍改 schema。
- `MUT-5102` 忽略 `PRAGMA user_version` 与迁移表不一致。
- `MUT-5103` 允许 `DATABASE_NEWER` 进入业务启动。
- `MUT-5104` 忽略已应用迁移 checksum 变更。
- `MUT-5105` 迁移不回滚 DDL/数据。
- `MUT-5106` 备份失败后继续迁移。
- `MUT-5107` 安装器先切换 `current` 再迁移。
- `MUT-5108` 配置迁移删除未知顶层字段。
- `MUT-5109` 把可重建缓存标记为事实数据（或反之）。
- `MUT-5110` 忽略插件/模型版本不兼容。

## 7. 平台与安装器测试

### 7.1 macOS
- 真实 `install.sh` 环境变量隔离到 `tmp_path`，不触碰真实 user profile。
- 成功升级、迁移失败恢复、旧程序启动拒绝新 DB。
- 菜单控制器启动/退出不影响服务；升级失败时菜单恢复到旧版本。

### 7.2 Linux
- Docker/CI 中真实 systemd 或等价子进程环境（若当前 CI 不提供 systemd，至少用安装脚本/服务编排层真实执行）。
- 验证 `apt`/安装脚本不会绕过迁移服务；服务停止、备份、迁移、启动顺序可观测。

### 7.3 Windows
- 复用同一 `migrate`/`backup` CLI；验证路径含空格、cp1252 输出不影响 JSON、`taskkill`/服务恢复。
- 不因 Windows 无法执行 POSIX 步骤而 skip 迁移核心；只跳过不可用的平台服务细节并另设 Windows 节点。
- Inno `windows.iss` 的 `[Code]` 必须实际调用随包 `quantide.service.windows_upgrade`：`PrepareToInstall` 先用暂存到 `{tmp}` 的**候选运行时**做只读 `prepare`（共享 `migrate check` + `check_verdict`，profile 根从既有 `millionaire-service.xml` 只读解析，恰一个 config/一个 data，二者须经 `paired_profile_id` 证明同一 `profile_id`（交叉配对报 `PROFILE_AMBIGUOUS`），候选须以注册的两根运行并回报其实际解析到的数据根（`app_state.app_home` > 同目录清单 > 环境），与注册不符报 `PROFILE_DATA_MISMATCH`；缺失/歧义/越界无副作用拒绝，不回退固定 `commonappdata/config`），在退出托盘/停服务/复制前判定，`ssPostInstall` 在 install/start 后做严格 `activate --service-xml`；prepare→重新注册的红灯要求 `prepare` 落本轮交接记录（已核验根、`profile_id`、候选版本、预检 XML 摘要），重新注册只登记该记录授权的同一对根且要求当前 XML 仍与预检字节一致：预检后 XML 换成另一套完整有效 profile B、记录缺失/被删、或无关 `QUANTIDE_*` 环境变量指向 B 时在写配置/调用 manager 前受控拒绝并保留原件（不得重读当前 XML 或信任环境重新推导，也不得当作全新安装），显式恢复走独立 recovery 授权，仅真正初装用默认根；用两个不同版本的临时运行时 + 真实 v1 SQLite 证明“旧运行时 CURRENT、候选运行时 pending”，并解析 `[Code]` 断言真实候选 helper 调用带 `--handoff` 与“拒绝时不动托盘/服务”的顺序，覆盖 A/A、真正配对分离根、交叉 profile、环境第三根、stale `app_home`、同根/分离/空格、无环境变量、XML 换 B 与无关环境变量指向 B 两个反例、删除 XML/删除记录，而非仅在模拟器或纯文本上断言。Windows 待迁移编排另需在隔离前缀 + 假系统管理器 + 真实冻结 v1 SQLite 上以真实 `create_profile_bundle`/`verify_profile_bundle`、`apply_pending_migrations`、`installer_recovery.recover_profile` 驱动 `windows_migration`：证明迁移成功但新版严格健康失败（`health_new` 返回 false 或抛错/超时）时**先对已启动的新服务发停止请求并核验结果**（无保留旧运行时也不得跳过停止，停不下报 `service_stopped=false` 并阻断恢复，拒绝信息不得谎称未启动服务）、再把核验备份重建到受控目标、证明迁前 CURRENT + 业务行一致、注册、旧版严格健康通过才报恢复，恢复出的旧服务健康探测返回 false 或抛错/超时都按不健康处理并对其发停止请求，只有真实注入的 stop 接口确认停止才报 `service_stopped=true`、缺省 stop 接口一律报 `false` 不得误报已停，迁移库留作证据不覆盖；旧运行时保全须在停旧服务与覆盖任何文件之前把已安装 `runtime` 复制到受控 `previous-runtime`，且证明绑定原运行时/复制物/执行器/确切版本四者一致——先证原运行时执行器报告真实版本，再要求复制物经留在保全树内的执行器报告完全相同版本（丢失同级文件改报其它版本即 `mismatch` 拒绝），逃逸保全树的执行器也拒绝，缺失源/目标已存在/复制失败/无法执行/`0.0.0` 占位都受控拒绝且只清理本轮确认创建的临时目标、绝不覆盖既有目标，保全失败时整条迁移在 `preserve` 阶段拒绝、不停止/不备份/不写入；保全成功后把保全旧执行器交给恢复路径并以它安装/启动旧服务、以其严格健康为准（含「generic health 通过但 preserved health 失败必须拒绝」反例），无保全运行时恢复受控拒绝；保全/恢复执行器须在中性 cwd + 隔离环境（不继承 checkout 的 `PYTHONPATH`/`PYTHONHOME`/用户 site，`PYTHONPATH` 仅指运行时自身根）实际从保全 runtime 加载 `quantide` 并证明模块来源落在保全树内、能跑恢复所需只读 CLI，绝不借用 checkout/开发 venv/主机同号新版模块（缺旧应用但主机版本同号也拒绝，且失败不申请启动旧服务）；Inno 在可验证保全/恢复前保持 pending 升级拒绝；apply 必须保留 `ApplyRefused` 真实 `from_version`/`stored_version`/`applied`/`backup_verified`/失败阶段，区分部分提交（磁盘停在中途版本，不称 v1 未动）与完整回滚/未提交，均不装/不启服务，有失败恢复不得返回安装成功；注册失败、恢复健康失败、无保留旧运行时都是受控拒绝不谎报恢复；CURRENT profile 为不停服务/不写备份的 no-op；`migrate` CLI 对 CURRENT 真实子进程 no-op 并对部分提交序列化真实事实且非零退出。darwin 证据不能替代原生 Windows 服务账户读写/ACL、文件锁与迁移锁、注册表/服务生命周期；这些仍列为未验证项，需在原生 Windows CI 补齐。

## 8. 门禁命令

实施后至少执行：

```bash
PY=.venv/bin/python
ART=$($PY -m scripts.artifact_paths)

# 1. 迁移/守卫/清单/备份/配置/模型/插件单测
$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/unit/quantide/data/test_schema_migrations.py \
  tests/unit/quantide/data/test_schema_guard.py \
  tests/unit/quantide/data/test_storage_manifests.py \
  tests/unit/quantide/data/test_production_profile.py \
  tests/unit/quantide/data/test_profile_initialize.py \
  tests/unit/quantide/data/test_data_manifest.py \
  tests/unit/quantide/config/test_config_migrations.py \
  tests/unit/quantide/service/test_upgrade_backup.py \
  tests/unit/quantide/service/test_model_format_version.py \
  tests/unit/quantide/factors/test_plugin_api_version.py \
  tests/unit/quantide/test_upgrade_cli.py \
  --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost \
  --junitxml="$ART/junit-upgrade-unit.xml"

# 2. 真实 CLI/安装器编排
$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/e2e/test_v06_upgrade_foundation.py \
  tests/quality/test_upgrade_contract.py \
  --junitxml="$ART/junit-upgrade-e2e.xml"

# 3. 官方 Agent Skill：两份一致、导出与旧版识别
$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/unit/quantide/test_skill_package.py \
  tests/e2e/test_v06_skill_install.py \
  --junitxml="$ART/junit-upgrade-skill.xml"

# 4. 原有全量/验收不回退
$PY -m scripts.artifact_paths --run $PY -m pytest tests/ground_truth tests/unit tests/quality \
  --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost \
  --junitxml="$ART/junit-full.xml"
$PY -m scripts.run_v05_acceptance --results "$ART/junit-full.xml"

# 5. 质量、类型、文档、布局
$PY -m scripts.artifact_paths --run $PY scripts/check_quality.py
$PY -m scripts.artifact_paths --run $PY -m mypy quantide
$PY -m scripts.artifact_paths --run .venv/bin/mkdocs build --strict --site-dir "$ART/site"
$PY -m scripts.artifact_paths --check-layout
git --no-pager status --short
```

## 9. AC 与测试映射

| AC | 主要测试层 | 关键证据 |
| --- | --- | --- |
| AC-5101 / AC-5102 | L1 / L4 | v1 基线、`tests/quality/test_v06_release_surface.py` 版本一致性、真实 CLI/health |
| AC-5103 / AC-5104 / AC-5105 | L1 / L4 | 事务回滚、checksum、跨进程锁 |
| AC-5106 / AC-5107 / AC-5108 | L2 / L4 | 启动守卫、数据库更新拒绝、未版本化库只读拒绝 |
| AC-5109 / AC-5110 | L1 / L2 | 非加法迁移 oracle（固定迁前事实、旧列一致、无 NULL/类型错误，六种错误 apply 被 verify 拒绝并回滚）、配置未知字段/脱敏 |
| AC-5111 / AC-5112 | L2 / L3 | 数据 manifest、插件/模型兼容 |
| AC-5113 / AC-5114 | L2 / L4 | 备份恢复、失败注入、磁盘/损坏 |
| AC-5115 / AC-5116 | L4 | CLI JSON/退出码、health 兼容 |
| AC-5117 | L4 / L5 | 安装器真实顺序与失败恢复 |
| AC-5118 | L5 | `tests/assets/upgrade/v06_v1_baseline/` 冻结 fixture→测试专用 v2（真实 `apply_migrations`）；第二版起增加上一发布版→当前 |
| AC-5119 | L2 / L3 | 两份 SKILL.md 字节一致、frontmatter 版本、wheel/安装包内嵌、doctor `skill_version` |
| AC-5120 | L4 | `skill install --target` 真实临时目录、UNCHANGED/UPDATED、第三方技能不被改写 |
| AC-5121 | L4 | `SKILL_OUTDATED` 诊断、退出码不变、安装器升级不改写外部副本 |

## 10. 发布阻断条件

以下任一条件成立，不得发布：

- 任一 `AC-5101`～`AC-5121` 无精确测试节点或节点被 skip/xfail。
- 迁移失败后数据库、配置、备份或旧服务状态无法解释或无法恢复。
- v0.6 fixture 无法升级，或升级后账户/订单/成交/持仓/模型/插件不可读。
- 安装器无法证明“先迁移后切换 current”。
- 备份未实际恢复验证，或备份包含未脱敏密钥且未限制权限。
- 质量、Mypy、布局、文档或既有 v0.5-001 验收回退。
- 发布说明缺少版本变化、备份、不可逆边界和恢复步骤。

## 11. Review 决策

1. 是否在 v0.6 发布前实现完整 L4/L5，还是先实现 L1–L3 + 手工安装器验收，L5 留到 v0.6.1。
2. 跨版本 fixture 是进入主仓库（二进制/Parquet）还是由 release CI 从已发布包生成并缓存。
3. 备份默认是否包含 `data_home`；若不包含，是否需要 UI 显式二次确认。
4. 失败安装器自动恢复数据备份，还是只保证旧数据未动并提供人工恢复命令。
5. `UNVERSIONED_LEGACY` 已按维护者定案关闭 adoption：普通启动与运维命令都只读拒绝，不提供开发/运维例外。
