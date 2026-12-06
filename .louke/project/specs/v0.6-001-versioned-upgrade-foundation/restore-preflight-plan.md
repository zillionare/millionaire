# FR-5106 恢复预检与后续生产恢复/回滚计划

- **Spec ID**：`v0.6-001-versioned-upgrade-foundation`
- **状态**：`Draft for review`。本片只交内部、完全无写的恢复预检；生产停服替换和故障注入留到下一片。
- **范围**：`quantide.migrations.restore_preflight` + `tests/unit/quantide/data/test_restore_preflight.py`。
- **关联**：[主规格](spec.md) §FR-5106、[接口契约](interfaces.md) §7、[测试计划](test-plan.md)、[验收标准](acceptance.md) AC-5113/AC-5114。

## 1. 本片已交付的预检契约

入口：

- `plan_restore(bundle_root, *, config_home, data_home=None, workspace_root=None, market_data_home=None)`
- `plan_rehearsal(bundle_root, sandbox, *, market_data_home=None)`

两者都只读，不创建目录、不写清单、不打开可写 SQLite、不创建锁文件。候选包先经
`verify_profile_bundle` 全量重验；调用者不能传入“已验证”状态、清单、摘要或通过翻转
`complete_backup`/`restore_ready` 获得授权。

允许条件：

1. 候选包严格校验通过，版本与当前程序支持的 `db_schema`/`config`/`data_layout` 一致；
2. 目标根是显式绝对路径、位于源码树之外、不含 `..`、祖先链无用户 symlink；
3. 同目录包映射为单一 `config_home == data_home`；显式给出的 `data_home` 必须先通过与
   config/分离 data 相同的字面绝对路径、`..`、祖先/末端 symlink、源码树/包/行情重叠
   检查，再按规范目标判定为同一根，不能靠 `resolve()` 直接接受别名；分离包映射为两个
   不重叠根；
4. 外部/共享工作区由显式 `workspace_root` 重定位，有效根与 config/data 不重叠；
5. 目标根不存在或为空；已存在内容只走拒绝分类；
6. 目标 profile 可证明为 `STOPPED`（仅当目标已有内容时探测；空/缺失根没有可占用的 profile）；
7. 显式或配置默认的行情根作为排除守卫，不包含、不写入、不删除，计划摘要固定 `market_data.included=false`。

计划同时记录恢复后的 `app_home`（原值非空时重定位到目标 data 根，否则保持为空）和每个
工作区的新的 `factor_dir`/`strategy_dir` 值；这些值只来自已验包与既有工作区规则。

稳定拒绝码：

| code | 条件 |
| --- | --- |
| `bundle_invalid` | 候选包损坏、篡改、声明为完整备份/可恢复、配对或布局矛盾 |
| `bundle_version` | 候选包格式或存储版本超前/不兼容 |
| `bundle_profile_missing` / `bundle_database` | 无法从已验包读取配对的 `profile_id` / 设置行 |
| `invalid_path` | 相对路径、NUL、`..` |
| `target_in_source` | 目标根位于源码树（含 symlink 别名） |
| `target_unsafe` / `target_not_directory` | 祖先、自身或有效工作区目标为 symlink / 非目录 |
| `target_unreadable` | 目标目录存在但无法读取 |
| `target_overlaps_bundle` | 目标根与候选包相等或互相包含 |
| `root_overlap` | config/data/外部工作区有效根重叠或外部根互相合并 |
| `layout_mismatch` | 同目录包给了不同 data 根，或分离包缺 data 根 |
| `layout_invalid` | 已验包的工作区事实/角色与设置矛盾 |
| `workspace_root_required` | 包含外部/共享工作区但没有显式重定位根 |
| `workspace_root_unused` | 没有外部/共享工作区却给了重定位根，拒绝静默忽略 |
| `target_active` | RUNNING / INITIALIZING / MIGRATING |
| `target_activity_unknown` | 锁路径不可安全判定 |
| `target_profile_same` | 目标已有同一 `profile_id`；候选包只能演练，不能覆盖 |
| `target_profile_different` | 目标已有另一个 `profile_id` |
| `target_secret_present` | 目标含 `.session-key` 等凭据文件 |
| `target_unknown_content` | 目标含未知文件、链接或非 CURRENT 内容 |
| `target_overlaps_market_data` | 目标根与显式/默认行情根相等或互相包含 |
| `market_data_invalid` | 行情根是相对路径、含 NUL 或无法解析 |
| `target_exists` | `plan_rehearsal` 的沙箱已存在（与演练入口一致） |
| `target_parent_missing` | `plan_rehearsal` 的沙箱父目录不存在（与演练入口一致） |

计划固定：`complete_backup=false`、`restore_ready=false`、`rehearsal_only=true`、
`can_replace_live_profile=false`。它是演练计划，不是生产恢复授权。

## 2. 复用边界

- 验包：`verify_profile_bundle`（含 SQLite 快照、两份清单配对、角色/哈希/版本/布局）。
- 布局：`restore_workspaces.plan_workspaces` 与 `workspace_value`，不重写恢复语义。
- 停止判定：`activity.inspect_profile_activity`，只读探测真实实例/初始化/迁移锁。
- 演练：`plan_rehearsal` 仅镜像既有 `restore_drill.restore_candidate_bundle` 的沙箱目录
  布局；本片不新增第二个恢复执行器。测试用真实演练结果交叉核对计划目标。

## 3. 生产恢复仍缺的条件

下一片“停服替换”至少需要：

1. **停服编排**：停止服务、等待后台任务退出、确认实例锁释放，并重新以真实锁证明
   `STOPPED`；本片只读探测，不启动/停止服务。
2. **替换写入器**：按本计划的显式根生成目标文件，使用私有暂存、逐文件身份校验、
   fsync 与原子不覆盖/原子切换；不能把候选包当完整备份直接覆盖在用 profile。
3. **完整备份前置**：当前候选包仍 `complete_backup=false`，不含行情、会话密钥、
   Skill 目标登记和完整用户事实；生产恢复必须要求独立验收过的完整备份，而不是本预检。
4. **回滚材料**：替换前对目标 profile 生成可验证快照；失败时恢复旧数据库/清单/配置，
   不留下半迁移状态。
5. **恢复后验收**：执行 `doctor`、真实启动守卫/健康检查，确认 `CURRENT`、账户/订单/
   成交/持仓/模型/报告可读，再启动服务。
6. **市场数据策略**：明确目标 data home 已有行情目录时的保留/复用规则；本片只保证
   计划不写、不删默认行情。
7. **CLI/安装器接线**：退出码、JSON 信封、备份路径、失败阶段与人工恢复命令；本片不接。
8. **Windows 原生**：锁探测与路径/权限语义尚未验证。
9. **故障注入**：ENOSPC、短写、重命名失败、并发替换、替换后崩溃、恢复中途进程被杀。
10. **授权模型**：候选包无签名；生产恢复需要明确“谁有权把哪个包恢复到哪个 profile”
    的授权事实，不能靠字符串或布尔标志。

## 4. 回滚仍缺的条件

1. 旧程序版本保留与原子切回（安装器 `current` 切换、服务重启顺序）。
2. 数据回滚只能来自替换前已验证快照；不能把“候选包存在”当回滚材料。
3. 失败诊断必须包含失败阶段、备份路径、回滚结果和旧数据可读性。
4. 迁移/替换/回滚的锁编排必须跨进程可证明，且崩溃后可重新获取。
5. 回滚后再次 `doctor` + 启动旧服务，确认没有“新程序 + 旧数据”或“旧程序 + 新数据”。

## 5. 下一片建议

只做“停服替换 + 故障注入”：

- 在真实临时 profile 上先演练“停服 → 预检 → 暂存替换 → doctor → 启动”；
- 注入 ENOSPC/短写/rename 失败/中途 kill，验证旧 profile 字节可读、锁可再次获取；
- 仍保持 `complete_backup=false`/`restore_ready=false`，不接 CLI/安装器，直到完整备份
  和回滚合同另行验收。

## 6. 本片证据

- `tests/unit/quantide/data/test_restore_preflight.py`：45 项，真实同目录、分离、外部/共享
  工作区；损坏/版本超前；活动/不可判定锁；祖先 symlink/非目录；根重叠；未使用/缺失
  重定位根；不同/同一 profile；`.session-key`/未知内容/链接；显式与默认行情根；市场
  行情字节稳定；`app_home` 重定位与演练值交叉核对；同目录显式 `data_home` 的末端/祖先
  symlink、`..`、相对路径拒绝与省略/规范绝对路径对照；摘要不含绝对路径；零写入。
- 仓外证据脚本 `/private/tmp/millionaire/86bf9d000c05/v06-restore-preflight/evidence.py`：
  **69 facts**，含真实临时目录树哈希、零写入、稳定拒绝码与真实演练交叉核对；PID 与
  可见测试名日志留在同一 artifacts 目录，不进入源码树。
- 同目录 data 根 oracle：`/private/tmp/millionaire/86bf9d000c05/v06-restore-preflight-samedir/`
  用独立复跑者的真实候选包副本验证 **12 facts**：三条红灯（末端/祖先链接、`..`、相对）
  全部在首次写入前拒绝，省略与合规绝对 `data_home` 都映射同一根且零写入。
- 敏感性：`/private/tmp/millionaire/86bf9d000c05/v06-restore-preflight/sensitivity.py`
  **4 facts**：绕过验包后，被篡改的候选包仍能生成计划；绕过停止判定后，运行中目标的
  首个拒绝码从 `target_active` 改变。另有源码内红测：把 `_require_stopped` 改成直接
  返回后，活动/不可判定锁 2 项测试失败。两条路径都说明守卫是实际生效的，不是装饰。
- `tests/unit/quantide/data/test_backup_bundle.py` 追加两项：旧 `bundle_version` 与超前
  `db_schema` 都抛 `BundleVersionError`（仍是 `BundleError` 子类），使预检的
  `bundle_version` 拒绝码有可区分的底层信号。
- 定向套件（本次同目录 data 根回修）：`test_restore_preflight.py` + `test_restore_drill.py`
  共 **86 passed**，使用 `scripts.artifact_paths --run`，PID 与可见测试名在仓外日志；
  本次未重跑无关长测。改前基线 `tests/unit/quantide/data` + backup CLI + startup/guard
  曾 **1506 passed**；`scripts.check_quality` 4/4 PASS；`--check-layout` 通过。

## 7. 本片：隔离演练选择标记切换

新增 `quantide.migrations.rehearsal_cutover`，只在本轮新建、仓外私有同目录演练根内切换
专用 `selection.json`：

- `create_rehearsal_root(parent)`：父目录显式绝对、仓外、无 `..`、祖先链无用户链接；
  新建唯一 `rehearsal-*` 根，在 `mkdir` 后立刻记录 `(st_dev, st_ino)`、规范路径和每个
  规范祖先的 `(path, st_dev, st_ino)`，并只在**进程内签发表**登记
  `token -> (identity, canonical)`。该表是真正的归属凭据；owner JSON 只是次级回执。
- `restore_rehearsal_slot(rehearsal, name, bundle_root)`：先由已验证的
  `plan_rehearsal` 事实做布局门禁，**在恢复写入前**拒绝分离布局（`layout_unsupported`）
  与外部/共享工作区（`workspace_unsupported`）；通过后才复用既有
  `_restore_with_ownership` 恢复为根内单段命名槽位；该内部入口在重建成功时由恢复写入方
  自己的 `_Created` 账本返回私有回执 `RestoreOwnership`（槽位根、内部 profile 根、各自
  `(st_dev, st_ino)` 与既有目录链），公开 `restore_candidate_bundle` 签名和返回值不变。
  随后先核对真实回执、再写槽位自有 `.slot.json`、发布后再复核回执，全部通过才在进程内
  槽位签发表登记 `(token, name) -> (槽位目录身份, profile 目录身份)`；回执与目标不符或目录
  已被替换（`slot_receipt_mismatch` / `slot_replaced`）时不写外来回执、不签发。
- `select_rehearsal_slot(rehearsal, name)`：在打开槽位内 SQLite/清单**之前**先要求目标槽位
  已在本进程签发且当前槽位目录与内部 `profile` 目录身份都未变（否则 `slot_unissued` /
  `slot_replaced`，不改标记、不删数据），读取内容后再查一次身份；随后校验 `CURRENT`、
  `profile_id` 与实际 `orders` 行；随后在根内
  `.cutover.lock` 独占协作锁下读取旧标记、同目录临时文件 + fsync + 原子 `os.replace`
  发布新标记，再重读标记并比较目标实际业务行；成功只可能指向本进程签发且完整校验的槽位。
- `read_rehearsal_selection`：对标记/槽位做相同的归属、`CURRENT`、`profile_id` 与业务行
  校验。

同进程故障回滚（本片新增）：

- 持有同一 `.cutover.lock` 期间完成“读旧选择 → 原子发布新选择 → 切换后校验”；校验失败
  或 replace 后目录 fsync 失败时，仅在仍有可靠归属时把专用 `selection.json` 原子写回旧槽。
- 结果结构化：`RehearsalCutoverError.actual_slot` 是失败后对标记的原始读取，绝不从异常名
  猜测；`recovery` 为 `confirmed` / `durability_unconfirmed` / `failed` / `uncertain` /
  `refused`。`confirmed` 只在回滚后重读到旧槽名、旧 `profile_id` 与旧 SQLite 业务行都一致
  时返回。
- 回滚前复核：根归属、当前标记仍指向本次新槽、旧槽仍已签发且身份/业务行未变；任一不满足
  即 `refused`，保留现场。外来标记、被替换根/槽位、旧目标不可验、无已验旧选择都拒绝回滚，
  不覆盖外来内容、不宣称恢复成功。
- 正常切换、切换前失败、旧选择缺失、回滚自身写失败、回滚 fsync 失败、回滚后重读不一致
  都有独立受控结果；`marker_write_failed` 仍是切换前失败且保留旧标记。

本次发布标记身份回执（本片退回修复）：

- 原子发布时由实际写入的临时文件描述符 `fstat` 取得 `(st_dev, st_ino)`，与写入字节一起
  组成 `PublishedReceipt`；即使 `os.replace` 后目录 fsync 失败，`MarkerUnconfirmed` 仍携带
  同一回执（低层原语在 `rehearsal_marker_io`，`_write_all` / `_fsync_directory` 仍保留为
  可替换 seam）。
- 切换后校验与回滚只认该回执：重开标记必须仍是同一普通 inode 且字节与发布时完全一致，
  否则 `marker_replaced` 并拒绝回滚；复制 JSON、同字节新 inode、事后 lstat 都不算所有权。
- 拒绝时不动旧目标、被移走的原标记与外来字节；`actual_slot` 只在根归属仍在、标记仍是
  回执对应的有界普通文件且契约完整时读取，否则为 `unknown`（不跟随链接、不打开 FIFO/
  设备、不无界读取、不回显非法 slot 字符串）。
- 回滚在旧槽核验与临时回滚文件写/fsync 之后、原子 `os.replace` 之前再做一次最终检查：
  根归属与本次预期标记回执必须仍成立。失败则不 replace，只删除有凭据的本次临时文件，
  保留原槽、被移走的标记与外来字节，报告 `refused`/`actual=unknown`，不宣称已回滚。
  这是最后一次检查，不是原子 compare-and-swap，也不构成任意并发防护。
- 正常切换、切换前失败、fsync 未确认、校验失败、回滚各结果与锁重获保持不变。

发布状态区分：

- `os.replace` 之前失败（写临时文件或 replace 本身）：`marker_write_failed`，旧标记
  字节与旧 profile 保持，锁可重获。
- `os.replace` 成功、目录 fsync 失败：进入同进程回滚。回滚成功并重读核实旧选择时为
  `switch_rolled_back` / `recovery=confirmed`；回滚标记已替换但持久性未确认时为
  `rollback_durability_unconfirmed`；回滚发布失败为 `rollback_failed`；回滚后重读不一致为
  `rollback_uncertain`；无已验旧选择、外来标记或旧目标不可验为 `rollback_refused`。所有
  结果都带失败后实际标记读取，不据异常名推断，锁可重获。进程被杀后的恢复仍不在本片。

归属与清理：

- 整棵演练树（含 owner JSON 与 token）复制到另一目录后，即使句柄字段自洽，也会因未在
  本进程签发而被拒绝（`root_replaced`）；替换根目录、祖先被用户链接替换同样拒绝。
- 创建失败时不再按名字删除 owner 文件（失败写入没有可靠 inode 凭据）；只删除能证明是
  本次创建、且仍为空且 inode 未变的根目录。外来文件/目录一律保留。
- 槽位签发表同样是进程内凭据：复制到另一槽名、同名替换、内部 `profile` 目录被换、
  恢复交接点把槽位原目录移走再放回字节相同的新目录、回执发布后故障而未成功签发，均在
  切换前受控拒绝，旧标记、被移走目录与外来数据不变。复制可复制的 `.slot.json` 回执不被
  视为凭据；身份来自恢复写入方的创建账本，不从成品路径反推。
- 明确不声称可防任意对抗性竞态；凭据是进程内的，不能跨进程重建，也不声称崩溃后可恢复。

本片仍未完成：生产替换/`apply`、安装器 `current`、服务启停、分离/多根/外部/共享工作区
切换、进程被杀后的恢复、跨进程凭据重建与临时文件清理。同进程回滚不能替代崩溃恢复，
也不声称进程内凭据可跨进程重建。候选 `complete_backup=false` / `restore_ready=false`
不变。

测试：`tests/unit/quantide/data/test_rehearsal_cutover.py`，**51 passed**（成功与切回、
replace 前写失败、replace 后 fsync 未确认、外部锁、损坏候选包、整树复制/伪造句柄/替换根/
祖先链接、创建失败不按名字删除外来/非空内容、复制到另一槽名/同名替换/内部 profile 被换/
回执发布后未签发、恢复交接点同字节新 inode 替换（回执前后各一例）、选择前先查身份再读
内容、槽位回执 fsync 未确认、切换后校验失败/回滚 fsync 失败/回滚写失败/回滚重读不一致/
回滚 confirmed 但原始读取不一致降级 uncertain/无旧选择/外来标记/旧槽被替换/根被替换/旧目标
业务行被改的回滚结果、回滚失败或不确定后锁可重获、切换校验 seam 同字节新 inode 标记替换
（发布后读与校验失败各一例）、fsync 未确认 seam 同字节新 inode 标记替换、旧槽核验 seam
同字节新 inode 标记替换（最终 replace 前检查拒绝且只清临时文件）、诊断读取不跟随链接/
不打开 FIFO/不读超限文件、真实空/非空外部工作区与分离/共享布局前置拒绝、合法同目录
本地布局、外来标记/槽位/额外字段拒绝、跨进程持锁与崩溃）。

本片仓外证据：`/private/tmp/millionaire/86bf9d000c05/v06-marker-final-check/evidence.py`
在真实临时 profile/候选包上验证 **137 facts**：私有根、两个 `CURRENT` 槽位、真实空/非空
外部与分离包的写入前拒绝、replace 前写失败保留旧标记/旧行/候选包、一次性 replace 后 fsync
失败自动回滚到旧槽并重读 actual 为 alpha / recovery=confirmed、锁可重获、整树复制与替换根
拒绝且外来内容不变、真实 beta 槽位复制成另一槽名/同名替换/内部 profile 被换均拒绝且标记与
复制内容不变、恢复交接点同字节新 inode 替换被拒且不写外来回执/不签发/被移走与替换目录都
保留、成功切换/切回与 `flags=false`；并独立覆盖同进程回滚矩阵：校验失败 confirmed、回滚
写失败 failed、回滚 fsync 未确认、外来标记 refused 且保留、旧槽被替换 refused 且保留、
无旧选择 refused、根被替换 refused 且外来与移动目录都保留、旧目标业务行被改 refused、
回滚失败或不确定后锁仍可重获并继续正常切换、回滚重读不一致 uncertain、
回滚 confirmed 但原始读取不一致降级 uncertain，均重读实际标记与旧业务行；并新增标记身份
回执矩阵：校验 seam 同字节新 inode 替换 `refused/unknown` 且被移走标记与外来字节都保留
（发布后读与校验失败各一例）、fsync 未确认 seam 同样拒绝、旧槽核验 seam 同字节新 inode
替换同样 `refused/unknown` 且两个标记保留、无临时文件残留、拒绝后锁仍可重获并继续正常切换、
诊断读取对 symlink/FIFO/超限/无回执均返回 unknown。定向套件（cutover + preflight +
drill + backup bundle）**228 passed**，使用 `scripts.artifact_paths --run`，PID 与可见
测试名在仓外日志。

## 8. 本片：跨进程崩溃只读判定

新增 `quantide.migrations.rehearsal_crash_assessment.assess_crashed_cutover(root)`，
只读观察一个演练根，不选择、不回滚、不删除、不重建凭据：

- 读取 `selection.json` 形态（`absent`/`foreign`/`valid`）、标记 slot/profile、每个顶层
  槽位的 `.slot.json`、`CURRENT` 校验与真实 `orders` 行、协作锁可重获性、遗留
  `.selection.json.*.tmp`，以及可选 `.cutover-stage.json`。
- **先验证字面路径**：根必须是绝对、非 `..`、真实目录，本身不能是符号链接；祖先链复用
  cutover 的规则，只允许平台别名（`/tmp`、`/var` 等）是链接。根/祖先为用户符号链接时
  返回受控 `marker_state=unread`，不读取链接目标的 marker、槽位、订单、锁或阶段记录，
  不探锁，`reasons` 明确 `root_is_symlink`/`root_ancestor_symlink` 与
  `assessment_never_reads_through_links`。真实演练根、复制来的真实目录仍可观察。
- 槽位 `profile_id` 取自**严格核验且配对的真实 config/data 清单**（
  `profile.paired_profile_id`），不取可复制的 `.slot.json`；`.slot.json` 的 ID 作为
  `metadata_profile_id` 单独报告。元数据与真实清单不一致时保留真实 ID、标记
  `slot metadata profile id mismatch` 并报 `slot_metadata_profile_mismatch:<slot>`；
  marker 的 `profile_id` 与真实槽位 ID 不一致时报 `marker_profile_mismatch`。不把副本 ID
  当事实，也不从这些文件重建签发。
- 固定 `verdict=needs_review`、`authorizes_switch=false`；即使标记可读、所有槽位
  `CURRENT`、锁空闲，也不把可读当持久、不宣称恢复。
- 无凭据：进程内根/槽位签发不会从 owner JSON、`.slot.json` 或复制树重建；新进程不能据此
  选择/回滚。
- 只读保证：不创建、不覆盖、不删除任何文件；外来 marker/slot 链接只报告不清理；已存在
  锁文件只探测不 unlink（持有者报 `lock_not_reacquirable`）。
- 不跟随链接、不打开 FIFO/设备、有界读取；槽位 profile 校验复用 cutover 的
  `_inspect_profile`，避免复制校验逻辑。

新增最小阶段记录原语 `quantide.migrations.rehearsal_stage`：

- `StageRecord` / `write_stage_record` / `read_stage_record`，阶段仅 `before_replace`
  与 `after_replace`，同目录临时文件 + 文件 fsync + 原子替换 + 目录 fsync，读侧有界、
  拒绝 symlink/特殊文件/超限/契约不符。
- 明确只是**可复制的诊断证据**，不是凭据、不授权切换/重建，也不证明断电语义；写失败
  无部分/临时残留，replace 后目录 fsync 失败时记录仍可读但只是诊断。

两个真实跨进程 seam（`tests/unit/quantide/data/test_rehearsal_crash_assessment.py`）：

- 子进程 A 在自己的私有演练根恢复 alpha/beta 槽并选择 alpha，随后在 `before_replace`
  写出 `before_replace` 阶段记录并 `os._exit(9)`：旧 `selection.json` 字节不变，留下
  一个 `.selection.json.*.tmp`，旧/新槽业务行完整，锁可重获。
- 子进程 B 同样建立根并选择 alpha，随后在 `os.replace` 成功、目录 fsync 前 `os._exit(9)`：
  新标记可读为 beta，但没有目录持久性证据，也没有阶段记录；判定仍是 `needs_review`。
- 两个场景都由新进程只读判定：`observed_slot` 分别为 alpha/beta、槽位 `CURRENT`、
  真实 orders 与判定前后整树字节不变、`authorizes_switch=false`。
- 另有：可读标记但无阶段记录仍待核查；伪造/不一致阶段记录只报告不覆盖标记；整树复制与
  从磁盘 owner JSON 重建句柄仍只观察或拒绝（`root_replaced`）；外来 marker symlink 与
  slot symlink 不清理；另一进程持锁报不可重获且锁文件不被 unlink；阶段记录写失败无残留、
  目录 fsync 未确认时仍可读但不授权。
- 回修回归：根本身 symlink 与用户祖先 symlink 都报 `unread`、不读出两槽订单、不探锁、
  链接与目标树字节不变；受信平台别名仍正常观测；marker 与 `.slot.json` 同时改成同一假
  ID 时，槽位仍用真实清单 ID、保留真实 orders、报 `slot_metadata_profile_mismatch:alpha`
  与 `marker_profile_mismatch`，真实清单不被改写。

测试：`test_rehearsal_crash_assessment.py` **25 passed**，与既有 cutover **51 passed**
合计 **76 passed**（`scripts.artifact_paths --run`）。本片没有重跑无关全量；证据与 PID
留在仓外。

本片仍未完成：自动清理陈旧临时文件、自动崩溃恢复/切回、跨进程重建签发、真实断电语义、
生产 `restore`/`apply`、安装器 `current`、服务启停、多根/分离/外部/共享布局、CLI/安装器/
Windows 原生。候选 `complete_backup=false` / `restore_ready=false` / `rehearsal_only=true` /
`production_cutover=false` 不变。

本片仓外证据：`/private/tmp/millionaire/86bf9d000c05/v06-crash-assessment/evidence.py`
在真实临时 profile/候选包上验证 **72 facts**：两个真实子进程分别死在 replace 前与 replace
后/目录 fsync 前（退出码 9，前者旧标记仍 alpha 且恰有一个陈旧临时文件，后者可读 beta 但无
阶段记录）；新进程判定均为 `needs_review`、`authorizes_switch=false`、两槽 `CURRENT` 且真实
orders 完整、锁可重获、判定前后整树字节不变；可读标记仍待核查、伪造阶段记录不覆盖观测标记、
整树复制不获授权、从磁盘 owner JSON 重建句柄被拒 `root_replaced` 且标记不变、外来 marker
symlink 与 slot symlink 只报告不清理、外来字节不变；回修新增：根 symlink 与祖先 symlink 均
报 `unread`、不读出槽位/订单、链接与目标树不变；marker 与 `.slot.json` 同改假 ID 时槽位仍
用真实清单 ID、真实 orders 保留、报元数据与 marker 失配、真实清单不被改写。定向套件
（cutover + crash assessment + preflight + drill + backup bundle + production profile）
**274 passed**，使用 `scripts.artifact_paths --run`。

## 9. 本片：缺省 `--output` 保持拒绝并给出显式指引

先核实仓库内是否存在已商定、可证明安全的持久备份位置：没有。`docs/operations.md`、
`interfaces.md` 与 `spec.md` 都明确写着尚无安全默认位置；安装器契约里的
`<backup-root>` 只是调用方占位，不是可推断的默认值；`config_home/backups` 属于
profile 嵌套，会被既有目标校验拒绝。因此本片不发明默认位置，缺省 `--output` 继续
fail-closed。

实现：

- `quantide/service/backup_cli._require_output` 保持 `MISSING_OUTPUT` 与退出码 `2`，
  仍在 `_resolve_source` 之前执行，所以 profile 缺失时也先得到输出缺失诊断。
- 拒绝文案明确：当前工作目录和系统临时目录不是持久备份位置，命令不会自动选择或
  创建默认目录；必须显式给出仓外、父目录已存在且尚不存在的新目标，示例为
  `millionaire backup --output "$HOME/millionaire-backup-<日期>"`；目标不得含 `..`、
  不得经过用户创建的符号链接，也不得与 profile、用户工作区或源码树重叠。
- 显式目标仍复用既有 `_prepare_destination` 校验，不新增第二条路径规则。

真实 CLI 反例（`tests/unit/quantide/service/test_backup_cli.py`，真实子进程，隔离
config/data、cwd、HOME 与 TMPDIR）：

- 缺省 `--output`：JSON 与文本都以 `2` 拒绝、诊断 `MISSING_OUTPUT`，文案含显式
  示例；cwd/HOME/TMPDIR 前后为空，profile 字节不变。
- profile 缺失且缺省 `--output`：仍是 `MISSING_OUTPUT`，不创建 profile/data 根，
  证明缺省输出检查先于来源解析。
- 显式目标为 profile 内嵌套目录、用户祖先符号链接、已存在同名目录或含 `..` 的路径：
  都以 `2`/`DESTINATION_REFUSED` 零写入拒绝；已有同名目录保留原字节与条目，源
  profile 字节不变，cwd/HOME/TMPDIR 为空。

测试与证据：

- `tests/unit/quantide/service/test_backup_cli.py` **24 passed**（`scripts.artifact_paths
  --run`）；与 `test_upgrade_cli.py`、`test_backup_bundle.py` 合计 **135 passed**。
- 仓外证据脚本 `/private/tmp/millionaire/86bf9d000c05/v06-backup-output/evidence.py`
  在真实临时 profile 上运行真实 `python -m quantide.cli backup`，验证 **35 facts**：
  缺省/文本/缺 profile 三种拒绝、cwd/HOME/TMPDIR 零写入、源字节不变；嵌套、
  symlink 祖先、同名覆盖、`..` 四类显式目标零写入且诊断稳定。日志在
  `/private/tmp/millionaire/86bf9d000c05/v06-backup-output/evidence.log`。

### 待决（未实现）

若产品决定提供持久默认位置，以下是候选与必须回答的问题，本片未选型、未接线：

1. 用户可见目录（如 `~/Backups/millionaire` 或 `~/Millionaire/backups`）：便于用户
   找到和自行复制，但需要决定父目录不存在时是否创建、权限/配额、云同步目录、
   网络家目录与多用户隔离。
2. 平台应用状态目录（如 `$XDG_STATE_HOME/millionaire/backups`、
   `~/Library/Application Support/Millionaire/backups`、`%LOCALAPPDATA%`）：符合平台
   惯例，但属于隐藏状态，卸载/清理策略可能误删，且是否算“用户备份”需要产品定义。
3. 安装器或服务显式传入目录（如 `MILLIONAIRE_BACKUP_DIR`）：保持“只接受显式目标”
   的契约，但需要先完成安装器备份接线、权限/服务账户、用户覆盖优先级与
   `--backup-dir` 传递规则。

共同待决问题：默认位置由谁选择、是否保留/轮转/加密、磁盘不足或不可写时如何失败、
如何避免与 profile/工作区/源码树嵌套重叠，以及是否干脆保持“永远显式”。在这些问题
有结论前，缺省 `--output` 继续拒绝，不用 cwd 或 tmp 冒充持久备份。

## 10. 本片：显式 include-data 只读行情清单（未接 CLI）

目标是把 `--include-data` 的“要备份哪些行情”变成内部只读计划，先不改 CLI：

- `plan_profile_inventory(config_home, data_home, include_data=False)` 保持默认清单不变；
  显式传入 `include_data=True` 时，从实际配对 profile 的 `data_home` 调用
  `quantide.migrations.market_data_inventory.scan_market_data`。
- 已知持久布局来自冻结的 `DATA_STORES`（`data/bars/daily`、`data/bars/minute30`、
  `data/bars/index`、`data/index_weight`、`data/index_weight.parquet`、
  `data/limit_price`、`data/aux/*`、`data/calendar.parquet`、
  `data/stock_list.parquet`、`data/daily_basic.parquet`、
  `data/stock_status_pit.parquet`、`data/adj_factor.parquet`），逐项分类为
  `present`/`missing`/`duplicate`/`unresolved`。
- 同目录 profile 只规划 `data/`；核心三文件与本地 `factors`/`strategies` 在
  `market_data.deduplicated` 中报告为已由 profile 清单覆盖，不重复计入。
- 已知 store 锁（`<store>.lock`、初始化/实例/会话锁）排除；`.session-key` 与
  `skill-targets.json` 仅按名字识别，从不打开或读取。
- store 或树内出现 symlink、FIFO/设备等特殊文件、不可读项、未知根内容/未知结构
  目录，或与核心文件、配置事实、本地/外部用户工作区重叠时，一律记
  `unresolved` 且不跟随、不哈希、不静默丢弃。
- 空行情根或缺失 store 是合法的 `missing`；损坏 data manifest 在扫描前由
  `_prepare_source` 拒绝。
- 摘要只含角色、备份相对路径、状态/原因码、文件数/字节；不含绝对源路径、文件
  内容或密钥。`complete_backup=false`、`restore_ready=false` 保持不变；CLI 的
  `--include-data` 仍以退出码 `2` 拒绝，本片没有接线。

测试与证据：

- `tests/unit/quantide/data/test_market_data_inventory.py` **20 passed**（隔离同根/
  分离根、空行情、损坏、链接、特殊文件、未知内容、重叠、秘密/登记、重复 claim）。
- 与既有 `test_backup_inventory.py`、`test_user_staging.py`、`test_backup_bundle.py`、
  `test_restore_preflight.py`、`test_restore_drill.py`、`test_backup_cli.py` 合计
  **326 passed**（`scripts.artifact_paths --run`）。
- 仓外证据 `/private/tmp/millionaire/86bf9d000c05/v06-include-data/evidence.py`
  在真实临时 profile 上验证 **36 facts**：先跑无守卫 red 反例（跟随 symlink、
  读出 `.session-key`），再验证默认清单不变、分离/同根/空行情/损坏/链接/重叠/
  重复 claim 的 green 行为；记录实际哈希路径，证明秘密文件从未进入哈希。日志在
  `.../v06-include-data/evidence.log`。

仍未完成：CLI 接线、行情 copy/write 阶段、完整备份清单/恢复、外部行情根、
Windows 原生验证、v0.5 采用/转换。
