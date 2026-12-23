# 启停、升级与备份恢复

后台服务运行网页、同步任务和策略。macOS 默认提供菜单栏 **M** 控件，可查看状态、启停服务、打开网页和日志目录。退出菜单栏控件不停止服务，重新显示时打开用户“应用程序”中的 Millionaire，或运行 `millionaire control`。Windows 使用系统托盘控件，右键提供同类操作，双击打开网页；退出后可从“开始菜单 → Millionaire Controller”、桌面快捷方式或内置 `runtime\python.exe -m quantide.cli control` 重新打开。Ubuntu 桌面使用窗口式控制器。只停止某个策略请使用“系统维护 → 运行保障 → 运行时监控”。

## 日常启停

macOS 默认用户服务：

```bash
millionaire service status
millionaire service stop
millionaire service start
```

Ubuntu 系统服务：

```bash
sudo millionaire service status
sudo millionaire service stop
sudo millionaire service start
sudo journalctl -u millionaire -n 100 --no-pager
```

Windows 优先使用系统托盘菜单；命令行可在管理员 PowerShell 中运行安装目录自带 Python：

```powershell
& 'C:\Program Files\Millionaire\runtime\python.exe' -m quantide.cli service status
& 'C:\Program Files\Millionaire\runtime\python.exe' -m quantide.cli service stop
& 'C:\Program Files\Millionaire\runtime\python.exe' -m quantide.cli service start
```

更改安装目录后对应替换路径。不要在服务已经运行时再用前台命令启动第二实例。默认网页 `http://127.0.0.1:8130`，`/api/health` 返回进程存活与启动时存储版本快照。保留字段 `status`、`pid`、`edition`：运行正常时为 `200`/`ok`，运行时启动失败时为 `503`/`degraded`；存储契约未就绪时为 `503`/`blocked`。新增字段 `readiness` 表示 Web 进程与存储契约可用（启动时严格核验的 profile 为 `CURRENT`、存储版本匹配本程序且运行时引导未失败），`business_ready` 单独表示向导和业务是否已完成，因此首次安装仍返回 `200`/`ok` 并可进入向导。`version` 返回 app、db_schema、config、data_layout、plugin_api、model_format、cli_schema 与 skill（官方 Skill 未分发时为 `null`），`migration` 返回 `state` 与 `pending`；生产 registry 目前只有 v1，`CURRENT` profile 的 `pending` 必为空。`migration.state` 只有在 profile 已核验且数据库、config、data 版本都匹配本程序时才为 `CURRENT`；较新的 config/data/数据库分别报告 `CONFIG_NEWER`/`DATA_LAYOUT_NEWER`/`DATABASE_NEWER`，低版本只有在 registry 确有迁移时才报告 `MIGRATION_REQUIRED`，其他版本异常为 `UNKNOWN`，不虚报 `CURRENT`。快照在启动时由已接受的严格 profile 结论生成并只读缓存，健康请求不重开 SQLite、不探锁、不生成 sidecar、不执行迁移，也不回显 `startup_error` 原文、路径、`profile_id`、密钥或账户。健康响应不能替代数据完整性、行情新鲜度或策略对账结果。服务启动后会在启动自检通过时，用后台线程预导入第三方库（`arrow`、`numpy`、`pandas`、`polars`，以及已安装时的可选 `lightgbm`、`scikit-learn`），日志中显示“页面缓存预热完成”。预热**只做第三方库导入**：不导入任何项目模块，因而不读取数据库、不扫描插件目录、不执行用户策略、不调用运行时或布局逻辑，也不代表策略缓存已就绪；首个策略页仍会按数据库内容按需导入策略模块。预热失败或缺少可选 ML 依赖只影响首个页面的加载速度，不改变功能可用性。服务关闭时会通知预热线程停止并等待最多 5 秒，随后照常关闭数据库；即使线程超时，它也只继续完成第三方库导入，不会访问已关闭或重绑的 SQLite。

## 哪些目录需要保留

| 安装方式 | 配置/账户目录 | 默认行情目录 | 服务日志 |
| --- | --- | --- | --- |
| macOS 用户 | `~/.config/millionaire` | `~/.millionaire` | 配置目录的 `logs` |
| macOS 系统服务 | `/Library/Application Support/Millionaire/config` | 同级 `data` | 配置目录的 `logs` |
| Ubuntu 原生包 | `/var/lib/millionaire/config` | `/var/lib/millionaire/data` | systemd journal |
| Windows 原生包 | `C:\ProgramData\Millionaire\config` | 同级 `data` | `C:\ProgramData\Millionaire\logs` |

wizard 中自定义的数据目录优先；环境变量 `QUANTIDE_CONFIG_HOME` 可以指定配置目录。全新安装默认使用 `millionaire` 目录；升级已有安装时，如果新的 `~/.config/millionaire` 或 `~/.millionaire` 尚不存在，会继续使用已有的 `~/.config/quantide` 和 `~/.quantide`，避免丢失原配置与行情数据。配置目录中的 `quantide.db` 保存认证、配置、账户/委托/成交和跟踪事实；还应完整保留 `providers/`（含 `registry.json`）、`strategies/strategy_reports.json`、`consistency_report.json`、模型、`backtest_logs/`、`audit-reports/`、运行规格、日志及 `extensions/`。如通过向导或“系统设置 → 工作目录”将“用户因子目录”“用户策略目录”配置在配置目录之外，也需一并备份。日常日志中的目录和状态可以帮助核对服务实际使用了哪套配置。

源码前台运行时，未配置行情目录会使用系统临时目录中的 `millionaire/runtime-<用户标识>/market`；已有 wizard 数据目录优先于 `QUANTIDE_DATA_HOME`。长期使用应在 wizard 中选择持久目录，临时目录可能被系统清理。`start.sh` 的开发日志通过 `QUANTIDE_LOG_HOME` 设置，默认在上述临时根目录的 `logs`。原生安装器会显式设置表中的持久服务目录。源码树内部路径会被拒绝；完整解析与开发产物规则见[仓库布局](project-layout.md)。

### v0.6 存储清单

v0.6 的全新存储基线是 SQLite v1 加两份只读版本清单：配置目录的 `config_manifest.json` 和行情目录的 `data_manifest.json`。清单只记录版本、应用版本、时间、已知存储的相对路径、schema 版本以及“必须保留/可重建”标记，不读取也不写入配置内容、token 或账户信息。当前版本已接入**显式新建到仓外空白目标**、Web 启动守卫、只读 `doctor` / `migrate check`、`migrate apply` 真实写入链（CURRENT 只读 no-op；待迁移时先核验合格备份、持停服/迁移锁后逐步执行）、候选包 `backup`/`restore` 与只读校验，以及 `install.sh` 的 `check → 停旧服务 → 备份 → apply → 切换 current → 启动 → 健康检查` 编排。生产 registry 仍只有 v1，因此生产 CLI 的 `pending` 必为空，安装器的待迁移分支只能在测试 registry 下演练；覆盖既有 profile 的生产恢复/回滚仍未提供。

生产 profile 的完整只读判断使用唯一入口 `quantide.migrations.inspect_production_profile`：它一次读取数据库和两份清单，核对真实 v1 业务表/索引/外键、生产迁移 registry 的 checksum、严格的清单合约，以及两份清单是否记录同一个随机 `profile_id`，只有全部通过才返回 `CURRENT`。`profile_id` 不含路径、账户或版本信息，匹配文件整体搬到新路径仍可检查；老库和缺少标识的既有产物不会被自动补写。`quantide.data.schema_guard.inspect_storage` 仅做版本号初筛，不能作为启动或 CLI 的最终依据；单份清单各自合法也不等于配对成立。该配对只覆盖两份清单：数据库仍只按 v1 结构、迁移历史和 checksum 校验，没有独立标识；单独替换一张同样合法的 SQLite 文件不在本轮检测范围内，也不证明账户或数据归属。

全新 v1 初始化入口 `quantide.migrations.initialize_v1_profile` 接受显式、已存在、位于源码树之外的 config home 与 data home：`quantide.db` 和 `config_manifest.json` 属于 config home，`data_manifest.json` 属于 data home；省略 data home 时保持同目录形态。两个根分别解析并拒绝源码树别名、非目录和相互嵌套，且都确认全新后才允许写。完整 `CURRENT` 重跑只读返回、三文件不变；旧库、半成品、未知目录内容和源码树别名一律拒绝且不写。首次创建对每个根使用约定的空锁文件串行化，按规范化路径稳定顺序取得并在锁后复查；不同 config home 共用 data home 时不会抢用既有 `data_manifest`。初始化只生成一次 `profile_id` 并写入两份清单；两个各自完整的 profile 交叉交换数据目录会在完整检查中因标识不一致被拒绝，不写任何文件。失败按阶段报告并保留不可启动的半成品，不清理、不自动修复；跨目录不宣称三文件原子。该入口已由启动路径复用；完整 profile 的 `CURRENT` 重跑仍是只读幂等。CLI 目前只读，不调用该入口创建或补写任何文件。

已有目录缺少清单时不会自动补写；旧版数据库也不会被 adopt。v0.6 不支持从 v0.5 或更早版本升级；后续正式版本才通过迁移链演进。管理已有安装时仍按上一节完整保留配置与行情目录。

Web 启动现在先经过只读守卫 `quantide.migrations.inspect_startup_profile`：`quantide.app` 在导入页面模块和工厂之前检查，`create_app` 再检查一次。已有数据库先只读核对可读性与版本，再从持久化 `app_state.app_home`（其次同目录 data 清单、再次显式 `QUANTIDE_DATA_HOME`）定位数据目录，最后以 `inspect_production_profile` 判定；不会在已有 profile 时猜默认目录。只有完整 `CURRENT` 才通过无 DDL 的 `SQLiteDB.open_existing` 打开，不再运行 `_init_tables` 补列/建表。legacy、较新版、半成品、清单缺失、配对或摘要不符都会在写连接、认证表、恢复任务、扩展加载和后台任务之前拒绝，三个 profile 文件与目录内容不变；另一个进程持有 profile 初始化锁时以 `LOCKED` 零超时拒绝，不等待、不抢占。全新候选使用与 initializer 相同的只读 freshness 规则：只接受不存在或仅含空初始化锁与 `.session-key`/`.session-key.lock` 的目录，任何未知内容在页面导入前直接拒绝。空目录保留既有全新入口并创建同目录 v1 profile；数据库存在但清单缺失的目录不按全新处理。同一进程已打开该数据库时，只有 live connection 重新验证真实 `CURRENT`（路径、历史、校验和、冻结结构、两份清单配对）后才复用，路径或 `db.init` 本身不构成放行。向导最终数据目录选择、健康/版本 payload、`doctor` / `migrate check`、迁移写入链以及 `install.sh` 的测试 registry 编排已接入。覆盖既有 profile 的生产恢复/回滚和官方 Skill 随安装包分发仍未提供。向导/设置页把 `app_home` 改到新目录时还需在该目录建立 `data_manifest`，否则重启会在定位数据目录处 fail-closed。剩余风险：同目录 fresh profile 的清单位于 config home，而向导写入 `app_home` 前业务 `get_data_home()` 仍读取默认/环境行情目录；本轮守卫只验证 profile 清单，不重绑业务数据根。

### 只读存储诊断：`doctor` 与 `migrate check`

`millionaire doctor [--json]` 和 `millionaire migrate check [--json]` 复用与 Web 启动相同的严格 profile 定位与 `inspect_production_profile` 判定，并在任何 research runtime、Web 模块、SQLite 初始化或会话密钥写入之前分发。两者都只读：不创建配置目录、数据库、清单、锁或 SQLite sidecar，不 checkpoint WAL，不修改已有锁文件，也不执行任何迁移。无法确定数据目录、存在未合并 WAL、半成品或配对不一致时一律 fail-closed，不使用默认目录猜配。

`migrate check` 在 profile 为 `CURRENT` 之后才用生产 registry 计算待执行迁移。生产 registry 目前只有 v1 基线，因此 `CURRENT` profile 的 `pending` 必为空；测试专用的 v1→v2 registry 仅用于验证 `MIGRATION_REQUIRED` 映射，不会出现在生产 CLI 中。两者都输出应用、数据库 schema、配置、数据布局、模型格式、插件 API、CLI schema 与 Skill 版本；官方 Skill 尚未随安装包分发时 `skill` 为 `null`，命令显示“未分发（待后续工作包接入）”，不虚构版本或 `SKILL_OUTDATED` 诊断。

退出码：`0` 表示 `CURRENT`；`2` 表示配置不可用于检查（`MISSING` / `EMPTY`，不会当作迁移成功）；`3` 表示 `MIGRATION_REQUIRED`；`4` 表示不兼容或无法安全判定（`DATABASE_NEWER`、`CONFIG_NEWER`、`DATA_LAYOUT_NEWER`、`CHECKSUM_MISMATCH`、`UNVERSIONED_LEGACY`、`VERSION_TABLE_INCONSISTENT`、`UNKNOWN`）；`5` 表示 profile 锁被占用或其他执行/磁盘失败。v0.5 或更早的未版本化数据库只读拒绝并说明不支持，不提供 adopt 或补写，也不提示尚不存在的执行命令。

`migrate apply --backup-dir PATH [--json]` 的写入链已接通：`CURRENT` profile 返回 `CURRENT`、`pending` 为空、零写入且不创建备份目录；仍有待迁移步骤时必须提供 `--backup-dir`（缺失返回 `2`/`MISSING_BACKUP_DIR` 且零写入），随后独立核验该候选包属于当前 profile、版本与当前业务状态，并在持有停服锁与规范迁移锁后真实执行，成功返回 `status=MIGRATED` 与真实版本/`applied`，并按写后实际状态重算 `pending`/`diagnostics` 与文本。每个迁移一步一事务：若 v2 已提交、v3 verify 失败，真实库停在 v2，响应据实报告 `from_version=1`、`to_version=2`、`applied=[v2]`、`rolled_back=true`、`failed_stage=verify`，`pending` 只剩失败步骤，绝不谎报未改动或已到目标版本。核验不以包版本、`profile_core` 存在、路径或布尔标志单独授权；快照逻辑结构（表/索引/视图/触发器）须与当前源集合等价、完整迁移历史（含 `applied_at`、`app_version`）一致，业务行摘要用带类型 + 长度前缀的自定界编码。源在备份后新增/移除/修改任一用户表、索引、视图、触发器，或改动迁移历史，均视为不合格，在首个事务前拒绝且不改源。覆盖既有 profile 的生产恢复/回滚与 Skill 分发仍未接入；`restore` 只能把候选包重建到全新空目录（见下文）。生产 registry 仍只有 v1，因此生产 CLI 的 `pending` 必为空；安装器的待迁移分支（check → 停旧服务 → 备份 → apply → 切换 → 启动）已接通，但只能在测试 registry 下演练，生产环境不会触发。内部已提供停服 SQLite 冷快照、单库清单、三文件 profile 备份目录、只读文件清单计划、非核心用户文件受控暂存与候选 profile 包组装/离线只读校验原语（`quantide.migrations.backup` / `quantide.migrations.backup_manifest` / `quantide.migrations.profile_backup` / `quantide.migrations.backup_inventory` / `quantide.migrations.user_staging` / `quantide.migrations.backup_bundle`），其中候选包组装已由 `millionaire backup` 接入默认范围 CLI，候选包恢复到全新空目录由 `millionaire restore` 接入，其余原语仍未接入安装器，整体也不是完整可恢复备份：快照只接受通过生产 v1 校验、无 WAL/SHM/回滚日志 sidecar 的仓外已停止数据库，用 SQLite backup API 复制到新建外部目标并重新校验；单库清单只声明固定相对路径 `config/quantide.db`、已验证的 db_schema、时间、用途、范围、实际字节数与 SHA-256，并在快照复验通过后才以私有暂存原子不覆盖发布。三文件目录只把 `config/quantide.db`、`config/config_manifest.json` 和 `data_manifest.json` 组织到一次独占新建的仓外目标，保留两份清单原字节并复验真实 SQLite v1 结构与清单配对，完成后才最后发布 `backup_manifest.json`。只读清单计划在已校验的停服 profile 上从该 profile 自己的 `app_state` 解析 `factor_dir`/`strategy_dir`，列出核心三文件、已知配置事实与外部用户目录；默认工作目录缺失视为可选，存在却为普通文件/损坏或循环 symlink/任一用户可控祖先 symlink/不可读/无法解析/路径含 NUL/非法时记受控未解析；显式配置的缺失中间前缀、非目录前缀或其他不可达前缀立即记 `unreachable_prefix` 未解析，不 canonicalize 到其他目录；`..` 不吞掉链接检查，根级平台别名仅限实际系统路径 `/tmp`/`/var`/`/etc`/`/home` 作为祖先而更深用户 symlink 与最终组件链接拒绝，正确 canonical 外部目录仍可计划；遍历只读普通文件（FIFO 等特殊文件不打开、不阻塞）、顶层或子树枚举失败也受控，外部根互相嵌套不重复计划，只按 profile 明确证据排除日志/缓存/明确锁/已知凭据（用户树里的 `requirements.lock` 照常纳入，名字像 sidecar 但无法证明可丢的文件记未解析），并把默认完整行情显式排除；`skill install` 写入的 `config/skill-targets.json` 仅作为本机导出目标登记整体排除（不复制、不读取/遍历其中列出的 Agent 路径、绝对路径不入公开摘要，仅普通文件时排除，同名目录/链接/特殊文件仍记未解析）。末尾来源复核只覆盖核心三文件，非核心清单只是只读观察，不宣称写入阶段所需的一致性保证，也不承诺抵抗并发替换。只读清单计划本身不复制文件。非核心暂存在同一显式停服配对 profile 上重新生成可信 inventory，任何未解析都在写入前拒绝，然后只把计划中的非核心普通文件（配置事实、本地/外部用户目录）复制到一个全新 `0700` 的仓外私有目录：目标独占新建、绝对、无 `..`、在源码树外且不与 config/data/用户工作区相等或互相包含；相对路径逐段用 `ntpath.isreserved` 校验 Windows 设备名（含 `COM¹`/`LPT²` 上标与 `COM1.model` 扩展名包裹形式）、`<>:"|?*`、控制字符、尾部点/空格、盘符/绝对路径与大小写/文件-目录冲突，宁拒绝不误写；复制用 `O_NOFOLLOW`/`O_EXCL`（平台有 `O_BINARY` 时一并请求）二进制流式写入并算 SHA-256，来源以实际打开描述符取得的 dev/inode/size/mtime 绑定计划；目标从记录的根到叶逐段核对目录类型 + dev/inode，任一祖先缺失/链接/身份不符即停止，写入、重读与清理都不沿失去归属的路径访问后代；来源复核通过后、返回成功前再做目标树终检：只沿已验证归属的目录扫描，目标目录/文件集合须与本轮应创建者精确相符，每个期望文件须以实际打开 fd 的归属、字节数与 SHA-256 匹配，计划外项只拒绝、不读取内容也不删除；根或中间目录被替换后不再按旧路径写入或删除，失败只清理本次按 dev+inode 且祖先链可证明归属的文件/目录，不碰源或既有/并发文件，也不写可误认成完整备份的清单；共享 workspace 只暂存一次，任何被省略的空目录（含空树根）都以限制返回，不视为恢复已就绪，也不宣称联机/对抗并发替换的原子快照、终检之后的外部变更或原生 Windows 已验证。候选 profile 包在两者之上组装：同一显式停服配对 profile 上重新生成可信 inventory，先在全新独占目标的 `profile_core/` 复用三文件备份（SQLite backup-API 快照 + 两份原字节清单 + 内部 `backup_manifest.json`），再在 `user_files/` 复用受控暂存；两阶段前后重新生成 inventory 并要求配置根/数据根/工作区/items/exclusions 完全一致且覆盖完整，核对核心清单与来源同源、暂存集合与计划一致，源在两阶段间变化即失败；`bundle_manifest.json` 只在全部部件验证通过后独占发布，失败只清理祖先链可证明归属的产物、保留外来内容、绝不留成功标记；数据库项记录 SQLite 快照哈希而非来源库原字节。`verify_profile_bundle` 只凭包根离线重放 `profile_core` 配对与双方精确文件集合、角色/来源/字节/SHA-256，拒绝缺件/多件/链接/跨目录/错误字段/篡改；scope 为 `profile_bundle_candidate`，固定 `complete_backup=false`、`restore_ready=false`，未签名清单不能认证恶意整体重制，恢复语义另片验收。冷快照、单库清单与三文件目录都不包含配置 JSON、完整行情、因子、策略、扩展、模型或外部用户目录的复制结果；所有原语固定标注 `complete_backup=false`、`restore_ready=false`，不得作为完整 profile 恢复或 `migrate apply` 的合格备份；不支持联机/WAL 快照，不提供恢复。安装验收已接入版本感知健康消费者：`scripts/wait_for_service.py` 与 `scripts/verify_installer.py` 默认要求 `readiness` 为真布尔、`migration.state=CURRENT` 且 `pending` 为空、`status=ok`，并核对预期 app/db/config/data 版本与 `pid`/`edition`；预期版本来自本程序版本定义或已安装产物，不取自响应。缺字段、旧版本、非 `CURRENT` 或错误就绪都判失败，失败只输出固定原因码，不回显响应字段。`install.sh` 显式传 `--strict`，安装验收不会默认绕过版本检查；`--legacy-status-only` 仅供非安装旧消费者显式选择。对已有托管安装，`install.sh` 在暂存新版后先用暂存版本执行只读 `migrate check`：只有随包 `quantide.service.installer_apply_receipt --check` 从结构化 JSON 判为 `current`（`status=CURRENT`、`pending` 空、版本一致、退出码匹配）才走 CURRENT 快捷替换；判为 `pending`（退出码 `3`、`pending` 非空、目标版本更高）才进入停旧服务、冷备份、`migrate apply` 分支；空/截断/损坏/自相矛盾的 check 回执即使进程退出 `0` 也判 `invalid`，停在 `stage=check`，绝不切换。`backup` 同理，只有 `--backup` 判定为 `verified`（`status=VERIFIED`、`verified=true`、`output` 与本次目标一致、`complete_backup=false`/`restore_ready=false`、版本与核心文件齐全、退出码 `0`）才交给 apply，否则停在 `stage=backup` 且不执行 apply。apply 回执由同一 helper 严格解析（结构化 JSON、必需字段、状态/退出码/版本/已提交步骤一致性），并对 `migrated` 用暂存运行时、对干净回滚用旧运行时执行只读 `doctor` 复查磁盘版本；空/截断/重复字段/非预期退出一律不切换、不重启。回滚 trap 依据实际执行阶段清理：`check` 失败时只跑了只读检查，绝不碰服务、`current` 或重装；`stop` 未确认时保留旧服务原样；仅当本次确实停过旧服务且未切换 `current` 才重启旧服务；重启失败如实报“无法重启/请手动启动”，不假报已恢复。备份失败非零退出、不切换 `current`、不安装/启动新服务；迁移干净回滚（`source_modified=false`）时，安装器不只凭回执重启旧服务：它在停服锁内用现有 `verify_migration_backup` 复核本次备份与当前 config/data 根的完整迁移历史、schema 与业务摘要，只有完全一致才重启旧服务并报告“备份仍与当前 profile 一致、旧库未改”；若备份与当前业务事实不符（例如备份后丢失业务行）或无法复核，则不重启旧服务、明确标注“恢复未确认”，要求先对账或把备份恢复到全新目录；部分提交（`source_modified=true`）不切换 `current`、不启动任何服务、保持旧服务停止，报告中间版本、备份路径，并明确“未尝试数据恢复”（不把“未切换”当作“已恢复”，也不对未实现的就地恢复作承诺）；迁移成功但激活（健康检查）失败时执行安全回滚：先停止并确认新服务已停，用本次已核验备份经 `quantide.service.installer_recovery` 重建到安装根下的受控新目标（拒绝覆盖、重新验包、真实 `restore` 重建、只读 `doctor` 证明 `CURRENT` 且版本/配对/业务行与备份一致；恢复目标版本取自本次 `migrate apply` 回执的 `from_version`/已核验备份，不再硬编码 `1`），把 `current` 指回旧运行时并让其指向恢复出的 profile，只有旧版本健康检查通过才报告“已恢复”；已迁移的数据库保留为证据、绝不就地覆盖。切换 `current` 或启动旧服务前先用 `quantide.service.installer_registration` 预判该平台服务注册能否持久化恢复根：Linux systemd 仅保持持久服务基目录（默认 `/var/lib/millionaire`，可由 `MILLIONAIRE_SERVICE_HOME` 指定）可写，恢复根必须位于该基目录之下，unit 的 `Environment` 逐字写入这两个根（含空格时按单值引号转义），`ReadWritePaths` 同样按单条目序列化（含空格的基目录整体引号化，解析后条目恰为基目录与 `/run/<name>`，绝不拆成 `.../service`、`base` 或扩大到上层/任意根）、不放宽全局权限；Windows WinSW 与 systemd 共用同一“服务基目录”契约：`registration_supported` 预检与 `_install_windows` 实际写入的 `millionaire-service.xml` 绑定同一解析结果（含空格与分离根逐字写入），目标不在服务基目录之下时在写配置/调用管理器之前拒绝；无法安全持久化时在写 unit/配置或调用管理器之前拒绝，安装器不切换 `current`、不启动服务、不声称已恢复。macOS launchd 把实际 config/data 根写入作业，可持久化任意可读位置。若新服务停不下来、备份无法重建、注册不可持久化、或旧版本健康不通过，则不报告已恢复，保留证据并保持服务停止（按实际情况说明 `current` 是否已指回旧版本），要求先把备份恢复到全新目录。失败信息报告实际阶段（`check`/`stop`/`backup`/`apply`/激活/恢复/注册）、备份与恢复路径、旧数据状态。原生托盘/菜单存活检查仍走 `legacy_health` 的旧 `pid` 合同，不参与安装验收门禁。`backup` 只提供默认范围候选包（见下节），安装器用它生成迁前冷备份并交给 `migrate apply` 核验；迁移成功但新版健康失败时，安装器把备份重建到安装根下的受控目标（`MILLIONAIRE_RECOVERY_ROOT` 可覆盖，默认 `<install_root>/recovery/<version>.<pid>`）并让旧运行时指向它，已迁移的数据库保留为证据、不就地覆盖；重建/验证/旧健康任一步不通过都不报告已恢复并保持停服。用户也可用现有 `millionaire restore --bundle <备份> --target <全新目录>` 把备份重建到隔离目标后读取旧业务数据（沙箱恢复不等于安装器就地恢复，也不等于已重新激活服务）。仓内端到端测试用真实安装模板、临时托管前缀、假服务、真实 `backup`/`restore`/`doctor` CLI 与真实 SQLite，覆盖“部分提交后恢复隔离旧数据、篡改 manifest 或占用目标时拒绝且不切换不启动”与“迁移成功但新版健康失败后重建备份、旧版健康通过才报告已恢复”。

## 候选包备份：`millionaire backup`

`millionaire backup --output PATH [--json]` 是本版唯一的备份入口，且只产出**候选包**：它在显式隔离、已停止且通过生产 v1 校验的 profile 上创建默认范围候选包，随后从发布字节独立只读验包，只有创建与验包都成功才报告“已验证的候选包”。输出固定声明 `scope=profile_bundle_candidate`、`complete_backup=false`、`restore_ready=false`，并列出范围、未纳入项（默认排除的行情、运行期锁等）与限制。`--json` 走与其他命令相同的信封与退出码。

`millionaire backup verify --bundle PATH [--json]` 只读复验既有候选包，原 profile 目录移走后仍可用，并能发现缺件、多件、链接、跨目录声明与哈希篡改。`millionaire backup activity [--json]` 只读报告该 profile 是否可证明已停止（`STOPPED`/`RUNNING`/`INITIALIZING`/`MIGRATING`/`UNKNOWN`），拒绝时不写任何文件。

停止前置条件是真实内核锁，而不是端口、PID 或“没有 WAL 文件”的推断：命令先只读探测运行中服务持有的实例锁、初始化锁与迁移锁，任一被持有或无法安全判定即拒绝；随后在不等待的前提下持有该 profile 的初始化锁（启动守卫的第一步就是探测它），因此备份期间新启动的服务会被守卫拒绝。缺失的锁文件不会被创建，已有锁文件的字节不被改写；唯一例外是安装的 `filelock` 会在释放时删除初始化锁文件时，命令创建同名空脚手架并在结束时删除，使源目录前后字节一致。已越过守卫的并发启动由写入端前后两次来源清单比对兜住。

本版不支持也不接受 `--include-data`：命令在任何写入前以退出码 `2` 明确拒绝，绝不先接受再静默漏掉行情；缺少 `--output` 同样在读取来源前以退出码 `2` 拒绝，因为尚未提供安全的默认输出位置。当前工作目录和系统临时目录都不是持久备份位置，命令不会把它们当作默认值，也不会自动创建默认目录；拒绝信息会给出显式示例（如 `millionaire backup --output "$HOME/millionaire-backup-<日期>"`）并说明目标必须是仓外、父目录已存在且尚不存在、不含 `..`、不经过用户创建的符号链接、也不与 profile/用户工作区/源码树重叠。候选包可作为 `migrate apply` 的迁前备份，但必须再通过独立的 profile/版本/业务状态资格核验；它仍不是安装器完整备份，也不恢复行情、会话秘密或 Skill 目标登记。生产恢复另行发布。

退出码：`0` 创建并验包成功或验包通过；`2` 请求不合法、不支持的选项、缺少显式目标、已存在/重叠/不可用目标或没有可用 profile；`4` 来源不兼容、损坏或候选包无法验证；`5` 锁、磁盘或写入失败。

## 离线恢复到全新空目录：`millionaire restore`

`millionaire restore --bundle PATH --target PATH [--json]` 把一个已发布、可离线严格复验的候选包重建到一个**全新空目录**。它只从包内字节读取：先调用与 `backup verify` 相同的 `verify_profile_bundle`，再走现有恢复 drill 的沙箱布局与工作区规则，最后用生产 inspector 要求目标实际为 `CURRENT` 且 `profile_id` 配对一致。

- `--bundle` 必须是 `millionaire backup --output` 创建的候选包根；缺件、多件、链接、跨目录声明或哈希篡改会在首次写入前以退出码 `4` 拒绝。
- `--target` 必须是显式、仓外、父目录已存在且**尚不存在**的目录；已存在、源码树内、与候选包/默认行情根重叠、祖先含用户符号链接等目标以退出码 `2` 拒绝并保持原内容不变。
- 命令**不覆盖**任何既有 profile，也不是回滚入口：同 profile 目标同样被拒绝；没有“恢复到原目录”的选项。
- 支持候选包已声明的 profile 根布局（单一 `profile/` 根或分离的 `config/`、`data/` 根）、受控工作区布局与共享工作区证据；不支持的布局在写入前拒绝。
- 恢复后输出新的 `config_home`/`data_home`、`profile_id`、文件数、工作区与排除项；`complete_backup=false`、`restore_ready=false`、`replaced_existing_profile=false` 保持不变，默认行情、会话密钥与 Skill 目标登记仍不在范围内。
- 下一步：把 `QUANTIDE_CONFIG_HOME` 指向输出的 config home（分离布局再设置 `QUANTIDE_DATA_HOME`）后启动服务；同目录布局直接使用该 profile 根。

退出码：`0` 已恢复并通过 `CURRENT` 复核；`2` 请求不合法、缺少参数、候选包不存在或目标不安全/已存在/重叠；`4` 候选包损坏、不兼容或布局不受支持；`5` 锁、磁盘或写入失败。恢复过程只写新目标，失败时按既有 drill 规则只清理本轮可证明归属的产物，保留外来内容。

## 一致性备份

`backup` 只产出上述候选包；`restore` 只能把该候选包重建到全新空目录，尚不提供覆盖既有 profile 的生产恢复。`migrate apply` 已接入真实写入链（见上），但生产 registry 仍只有 v1，故生产环境不会进入迁移分支；安装器的备份/迁移编排依赖测试 registry 演练。内部只实现了停服 SQLite 冷快照、单库清单、三文件 profile 备份目录、只读文件清单计划、非核心用户文件受控暂存与候选 profile 包组装/离线只读校验原语：来源必须是仓外、已停止、无任何 WAL/SHM/回滚日志 sidecar 且通过生产 v1 版本/结构校验的数据库；目标必须新建且不在源码树，使用 SQLite backup API 写入受控暂存文件并以原子不覆盖方式发布，POSIX 文件权限 `0600`。单库清单只在快照复验通过后写入固定 `config/quantide.db` 的版本、时间、用途、单库范围、实际字节数与 SHA-256，以私有暂存原子不覆盖发布，POSIX `0600`；校验会重新读取真实文件、检查大小/摘要/版本/结构和 symlink，绝不修改或删除文件。三文件目录则要求显式、仓外、已停止且完整配对/校验为 `CURRENT` 的 v1 config/data 根，把 `config/quantide.db`、`config/config_manifest.json`、`data_manifest.json` 组织进一次独占新建的目标，保留两份清单原字节，逐文件核对实际字节/SHA-256 并复验备份内 SQLite 结构与清单配对，完成清单最后发布；已有目录、嵌套或源码树目标、来源变化或 sidecar 均拒绝，失败只清理本次可证明创建的文件。只读清单计划不复制文件：它从该 profile 的数据库只读解析实际 `factor_dir`/`strategy_dir`（空值使用该 profile 自己的默认目录，不读当前进程环境或另一个 profile），列出核心三文件、已知配置事实与外部用户目录，按稳定去重的相对布局规划；默认目录缺失允许，存在却为普通文件/损坏或循环 symlink/任一用户可控祖先 symlink/不可读/无法解析/路径含 NUL/非法时记受控未解析（`..` 不吞掉链接检查，正确 canonical 外部目录仍可计划），遍历只读普通文件（FIFO 等特殊文件不打开、不无界等待），顶层或子树枚举失败也受控，外部根互相嵌套不重复计划；只按 profile 明确证据排除日志/缓存/明确锁/已知凭据，用户树里的 `requirements.lock` 照常纳入，名字像 sidecar 但无法证明可丢的文件记未解析；`config/skill-targets.json` 仅作为本机导出目标登记整体排除（不复制、不读取/遍历其中列出的 Agent 路径、绝对路径不入摘要，仅普通文件时排除，同名目录/链接/特殊文件仍记未解析）；候选包不携带导出目标位置，恢复后需由 `skill install` 重新注册本机导出根；完整行情默认不纳入，公开摘要不含绝对路径或机密。末尾来源复核只覆盖核心三文件，非核心清单只是只读观察，不宣称写入阶段所需的一致性保证，也不承诺抵抗并发替换。非核心暂存重新生成可信 inventory，未解析先拒绝，只复制非核心普通文件到全新 `0700` 仓外私有目录；来源以实际读到的描述符 dev/inode/size/mtime 绑定，目标从记录根到叶逐段核对目录类型 + dev/inode，任一祖先缺失/链接/身份不符即停止写入、重读与清理；来源复核通过后、返回成功前再做目标树终检，只沿已验证归属的目录核对目录/文件集合与计划精确相符，期望文件以实际打开 fd 的归属/字节/SHA-256 匹配，计划外项只拒绝不读取不移除；写后重读核对字节/摘要并复核来源未删除/替换/新增；Windows 歧义名（`ntpath.isreserved` 设备名、非法字符、尾部点空格等）在写入前拒绝；失败只清理本次祖先链可证明归属的文件/目录，不写清单、不重建空目录、共享 workspace 只暂存一次，任何省略的空目录（含空树根）都以限制返回，不视为恢复已就绪，也不宣称原子并发快照、终检之后的外部变更或原生 Windows 已验证。候选包只在全部部件验证通过后独占发布 `bundle_manifest.json`，失败清理可证明归属产物且不留成功标记；`verify_profile_bundle` 仅凭包根离线重放 core 配对与双方精确集合、角色/来源/字节/SHA-256，读内容前先按与 writer 相同的可移植路径规则（段、绝对/盘符、反斜线、`<>:"|?*`、控制字符、设备保留名、尾点/尾空格、大小写与目录前缀/文件-目录别名）拒绝 writer 不可能发出的用户路径且不依赖主机文件系统，拒绝缺件/多件/链接/跨目录/错误字段/篡改；数据库项为 SQLite 快照哈希而非来源库原字节，scope 为 `profile_bundle_candidate`，未签名清单不能认证恶意整体重制。内部演练原语 `restore_candidate_bundle(bundle_root, sandbox)` 只接受已严格校验的候选包与一个显式、仓外、全新的私有沙箱：按候选包声明的 profile 根布局在沙箱内新建单一 `profile/` 根（同目录）或 `config/`、`data/` 两个根（分离）及工作区，恢复 SQLite 快照与两份原始配对清单，按受控角色把非核心用户事实映射到沙箱，只在恢复出来的数据库里重定位配置行，不按快照绝对路径写回或探测原目录，也不修改候选包。候选包格式版本 3 为每个工作区携带一个受控、无原机路径的布局事实（隐式默认/显式本地默认/显式外部/共享归属），并携带受控的 profile 根布局事实（same_directory/separate），均由写入端从已检查的实际 profile 计划产生；更早或缺少这些事实的包在清单阶段拒绝而不是猜测。`verify_profile_bundle` 在严格校验 core/快照哈希与结构后，只读从包内已验证快照取 `factor_dir`/`strategy_dir`（不访问旧主机），用与恢复相同的纯规则把该事实与设置的空/非空或相等、活跃与留存角色、共享排除/限制统一交叉校验；仅改包级 JSON 的恶意重标在验包阶段即拒绝且错误不泄露路径；但仅凭非空历史字符串无法证明“无其他证据的空 local/external”之间的恶意重标，本原语不作此承诺。恢复复用同一规则：空值只匹配隐式默认并保留为空、使用沙箱 `config/<name>` 隐式默认根（活跃文件为 base role）；显式本地默认指向沙箱 `config/<name>`；显式外部指向沙箱 `<name>` 独立根，即使外部根本身是空的也重建该有效根，同名本地 `_local` 文件作为留存副本保留；角色/路径自相矛盾、事实缺失或与存储值/布局冲突时受控拒绝，不凭目录后缀或旧绝对路径猜测。无签名包不证明历史主机状态，本原语只重建有效工作区根，不声称保留所有嵌套空目录或其元数据。`app_home` 非空时重定位到沙箱 data 根；同目录恢复的 data 根与 config 根相同，空 `app_home` 由该根内的 data 清单定位，启动守卫/doctor 必须解析到沙箱而不是默认行情目录。随后用严格 inspector 要求实际沙箱目标为 `CURRENT` 并保留 `profile_id` 配对，并回读恢复数据库的实际设置、从这些有效目录核验业务文件（而非只检查沙箱存在同名字节）。首片支持分离 profile 与可离线证实的共享外部工作区：共享恢复只在候选包带受控去重证据（共享限制 + `user-files/strategies` 的 `duplicate_source` 排除）、factor 为保留方、两项存储设置非空且字面相等时进行，重建一个沙箱 `factors` 活跃根并把两项设置指向它；反向也要求互证：已核验 SQLite 中两项非空且字面相等时必须同时存在共享声明，否则受控拒绝，避免自洽但冲突的清单把本地留存副本变成活跃策略。同名 `_local` 留存副本各自保留在 `config/factors`/`config/strategies` 且不挤占活跃目录；空共享根重建一个空活跃根；两项都空仍按两个隐式默认处理；不同原始字符串不当作等价平台别名，证据冲突或无法证实的工作区/重复角色映射受控拒绝。已知空目录限制照常保留；沙箱路径在首次写入前按字面检查绝对、无 `..`、父链无用户创建的 symlink（仅允许既有受信平台前缀 `/tmp`/`/var`/`/etc`/`/home` 作为祖先），已存在/与包重叠/源码树内目标零写入拒绝；每次打开目标、复核或重定位 SQLite 前都沿本次创建的目录链重新核对 dev/inode，文件身份取自实际创建 fd 而非事后路径认领，SQLite 读写只针对已核验身份的既有库、不静默创建空库；首次写入失败（含 ENOSPC）转为受控错误并只清理本轮可证明归属的产物，中途外来替换/新增内容保留、不删除任何仓外真实文件，也不留就绪标记。该原语不是生产 `restore`/`apply`，仍固定 `complete_backup=false`、`restore_ready=false`，不恢复默认排除的行情、会话秘密或 Skill 目标登记。冷快照、单库清单与三文件目录都不包含配置 JSON、完整行情、因子、策略、扩展、模型或外部用户目录的复制结果；所有原语固定标注 `complete_backup=false`、`restore_ready=false`，不得当作完整可恢复备份；不接受联机/WAL 源，也不提供恢复或 CLI。不要把单文件快照、单库清单、三文件目录、只读清单计划、非核心暂存或候选包称为完整可恢复备份。

可靠的简单做法是：

1. 记录版本、配置目录、行情目录及可能独立配置的“用户因子目录”和“用户策略目录”，使用控制器或服务命令停止后台服务。
2. 确认服务已停止且没有另一个前台实例，完整复制/归档配置目录、行情目录、用户因子目录和用户策略目录。
3. 不遗漏 SQLite 的同目录辅助文件、JSON（如 `registry.json`、`strategy_reports.json`）、Parquet 分区和索引；不能只拷一张表。
4. 备份保存在独立位置并标记时间/版本，再启动服务。

离线备份应在副本上验证：数据库完整性、行情可读性、报告可重开、账户与运行规格一致。备份含认证与 token，分享排障材料时不要直接上传整份备份。

## 恢复

停止服务，先保存当前故障目录，再在空的目标位置恢复同一时间点的完整备份。恢复原目录关系和服务账户权限，使用兼容程序版本启动。逐项检查登录、数据范围、账户持仓/活动委托、策略运行状态及行情源。不要混合不同时间的数据库和运行规格。若业务状态仍不明确，先停止相应策略并核对，不以反复重启替代对账。

## 升级与卸载

升级前做一致性备份，下载并校验同平台新版本，再重复运行安装程序。**升级后仿真策略如何恢复**：系统自带策略（且只用内置因子）经过官方验证，程序升级后服务重启时会自动继续运行，不需要重新做策略验证；升级可能让自带策略的表现与以前不同，建议重新跑一次回测确认效果（“策略验证”检查策略代码有没有错误，和“回测”看收益是两回事）。自己开发的策略或带自定义因子的策略，升级后如果策略内容或自定义因子内容有变化，就不会自动恢复，会在「交易(仿真)」页显示「已暂停」和需要重新做一次策略验证的提示；重新验证通过并重新转入仿真后才会继续运行。旧版本保存的仿真记录缺少核验信息时，系统自带策略同样会自动继续运行，自己开发的策略则需要重新验证。

此外升级至 v0.5 需留意行为变更：自定义 Dataset Provider 启用更严格的模块白名单静态扫描（旧自定义 `PASS` 可能转为 `STALE`/`FAIL`）；损坏的 `registry.json` 直接报错阻断而不静默回退；回测默认滑点为 `0.001`，`stamp_tax` 统一折叠入 `stamp_duty`；日线策略的 `cheat_on_close` 需要实时行情，30 分钟仅内置策略的受信入口支持。升级成功后核对服务版本、数据目录、扩展加载和关键报告。macOS 安装脚本会在新服务检查失败时尝试恢复上一程序版本；它不代替数据迁移前的备份。

默认卸载保留持久数据及扩展。Ubuntu `apt remove` 保留，`apt purge` 删除持久目录；Windows 卸载中的显式删除数据选项会清除，macOS 使用安装时输出的卸载脚本。重新安装前明确是保留旧账户还是创建新实验，不要误将旧柜台数据库当作新本金。

## 服务器与重启

Ubuntu/Windows 系统服务随开机启动；macOS 默认 LaunchAgent 随用户登录启动，无人登录服务器需另外配置系统 LaunchDaemon，见[安装](native-installation.md)。同版本下的自动进程恢复与启动前快速复核（未升级/未改代码及因子）已经纳入验收，真实操作系统断电及多个完整交易日无人值守的范围见[平台验证边界](scope.md)。

## v0.6 已知限制

- **Windows 待迁移升级受控拒绝**：当前 Windows 原生安装器（Inno Setup + WinSW）采用原地覆盖安装，不保留独立的旧版本运行时，因此无法在迁移后新版健康检查失败时执行完整回滚。为了保护用户数据，Windows 安装器在检测到待迁移升级（`MIGRATION_REQUIRED`）时，会在退出托盘、停止服务或覆盖任何文件之前受控拒绝并说明原因；不需要数据迁移的升级照常进行。v0.6 生产迁移注册表仅含 v1 基线，因此在 v0.6 自身不会触发该拒绝；在首个变更数据格式的正式版本发布前，应将 Windows 安装器升级为与 POSIX 一致的版本化目录与 `current` 切换模型。
- **Windows / Linux 原生平台验证范围**：Windows 原生服务账户 ACL、文件锁/迁移锁与注册表/服务生命周期，以及 Linux `.deb` 安装包维护脚本，尚未在对应原生操作系统真机上完成实测验证。
- **30 分钟 `cheat_on_close` 商业版实盘接线**：AC-6001 在社区版（CE）中已通过回测、仿真、影子对照与离线会话适配器验证，且社区版实盘部署门禁保持关闭；`millionaire pro` 的实盘 30 分钟实时行情接入与端到端实盘下单接线属于商业版外部范围，未在社区版中验证。
