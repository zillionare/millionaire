# 版本化升级与存储演进 — 测试与门禁计划（Test Plan）

- **Spec ID**：`v0.5-002-versioned-upgrade-foundation`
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
| **L0 冻结 fixture oracle** | `tests/assets/upgrade/v0_5/`，提交只读 fixture；测试先复制到 `tmp_path` | 提供 v0.5 的数据库、配置、最小账户/订单/成交/持仓、模型 metadata、数据 manifest 和最小 Parquet；验证迁移前后事实不丢失 |
| **L1 迁移内核单测** | `tests/unit/quantide/data/test_schema_migrations.py` | registry 顺序、checksum、事务、`user_version`、锁、verify、失败回滚、测试专用 v1→v2 迁移 |
| **L2 兼容守卫/配置/备份单测** | `tests/unit/quantide/data/test_schema_guard.py`、`tests/unit/quantide/config/test_config_migrations.py`、`tests/unit/quantide/service/test_upgrade_backup.py` | CURRENT/MIGRATION_REQUIRED/DATABASE_NEWER/UNVERSIONED/CHECKSUM/LOCKED、配置未知字段、敏感信息、SQLite backup API、manifest 校验 |
| **L3 数据/模型/插件兼容** | `tests/unit/quantide/data/test_data_manifest.py`、`tests/unit/quantide/service/test_model_format_version.py`、`tests/unit/quantide/factors/test_plugin_api_version.py`、`tests/unit/quantide/test_skill_package.py` | 事实/缓存分级、manifest 原子切换、旧模型拒绝、插件隔离、单坏插件不影响服务；官方技能两份一致、frontmatter 版本与插件契约绑定 |
| **L4 CLI/健康/安装器编排** | `tests/unit/quantide/test_upgrade_cli.py`、`tests/e2e/test_v05_upgrade_foundation.py` | JSON 信封、退出码、health 版本字段、真实子进程 migrate/backup、安装器顺序与失败恢复 |
| **L5 跨版本与发布门禁** | `tests/quality/test_upgrade_contract.py`、`scripts/verify_installer.py` 升级路径 | v0.5 fixture→当前、上一发布版→当前、安装器成功/失败、质量/布局/文档 |

## 3. 冻结 fixture 设计

### 3.1 `tests/assets/upgrade/v0_5/`

建议内容：

```text
v0_5/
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
- v0.5 发布时冻结；之后不得用当前代码重新生成同一版本 fixture 掩盖格式变化。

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
| 当前库启动 | v1 fixture | 无写迁移；业务启动；健康 `readiness=true` |
| 需要迁移 | v1 fixture + 测试 v2 | `migrate check` 返回 `MIGRATION_REQUIRED`/退出 3；启动被阻断；数据库未改 |
| 已迁移 | apply 成功后 | `user_version`/迁移表一致；verify 通过；业务可读账户事实 |
| 数据库更新 | fixture 写入 v99 | `DATABASE_NEWER`/退出 4；不启动业务，不降级 |
| 配置/数据布局更新 | config/data manifest 写入 v99 | 拒绝启动，提示安装匹配程序或恢复备份；不自动改写 |
| checksum 篡改 | 已应用迁移变更 | `CHECKSUM_MISMATCH`/退出 4；不重跑，不写库 |
| 未版本化库 | 无迁移表但有数据 | `UNVERSIONED_LEGACY`；无自动 adoption；受限 adoption 仅对结构完全匹配库成功 |
| 并发生成 | 两进程 apply | 一个成功，一个 `LOCKED`；数据库仅执行一次 |
| 迁移中途失败 | 测试 v3→v4 在写入后抛错 | DDL/数据/记录/user_version 全回滚；备份可恢复 |
| 备份磁盘失败 | 写入目标不可写/模拟 ENOSPC | 不切换版本；旧服务仍可启动；错误含阶段/路径 |
| 恢复损坏备份 | 篡改 manifest/hash | 拒绝恢复；原数据不变 |
| 配置迁移 | 旧 config + 未知字段 | 已知字段迁移，未知字段保留，版本递增，密钥不泄露 |
| 插件 API 高版本 | 插件 `api_version=99` | 标记 INCOMPATIBLE，跳过且不影响内置因子/其他插件 |
| 模型格式高版本 | model_format_version=99 | 拒绝加载，不静默解释；运行中 Paper 状态不变 |
| 安装器成功 | 旧服务 + v1 数据 + 测试 v2 | check→stop→backup→apply→swap→start→health 顺序正确；升级后事实一致 |
| 安装器失败 | apply 失败 | 不切换 current；停止新服务；恢复备份；旧服务启动；失败诊断完整 |
| v0.5→当前 | 冻结 v0.5 fixture | v0.5 首次发布前用测试专用 v1→v2 迁移证明；账户/订单/成交/持仓/模型/插件/报告可读 |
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

## 8. 门禁命令

实施后至少执行：

```bash
PY=.venv/bin/python
ART=$($PY -m scripts.artifact_paths)

# 1. 迁移/守卫/备份/配置/模型/插件单测
$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/unit/quantide/data/test_schema_migrations.py \
  tests/unit/quantide/data/test_schema_guard.py \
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
  tests/e2e/test_v05_upgrade_foundation.py \
  tests/quality/test_upgrade_contract.py \
  --junitxml="$ART/junit-upgrade-e2e.xml"

# 3. 官方 Agent Skill：两份一致、导出与旧版识别
$PY -m scripts.artifact_paths --run $PY -m pytest \
  tests/unit/quantide/test_skill_package.py \
  tests/e2e/test_v05_skill_install.py \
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
| AC-5101 / AC-5102 | L1 / L4 | v1 基线、版本一致性、真实 CLI/health |
| AC-5103 / AC-5104 / AC-5105 | L1 / L4 | 事务回滚、checksum、跨进程锁 |
| AC-5106 / AC-5107 / AC-5108 | L2 / L4 | 启动守卫、数据库更新拒绝、未版本化 adoption |
| AC-5109 / AC-5110 | L1 / L2 | 非加法迁移 oracle、配置未知字段/脱敏 |
| AC-5111 / AC-5112 | L2 / L3 | 数据 manifest、插件/模型兼容 |
| AC-5113 / AC-5114 | L2 / L4 | 备份恢复、失败注入、磁盘/损坏 |
| AC-5115 / AC-5116 | L4 | CLI JSON/退出码、health 兼容 |
| AC-5117 | L4 / L5 | 安装器真实顺序与失败恢复 |
| AC-5118 | L5 | v0.5 fixture→当前；第二版起增加上一发布版→当前 |
| AC-5119 | L2 / L3 | 两份 SKILL.md 字节一致、frontmatter 版本、wheel/安装包内嵌、doctor `skill_version` |
| AC-5120 | L4 | `skill install --target` 真实临时目录、UNCHANGED/UPDATED、第三方技能不被改写 |
| AC-5121 | L4 | `SKILL_OUTDATED` 诊断、退出码不变、安装器升级不改写外部副本 |

## 10. 发布阻断条件

以下任一条件成立，不得发布：

- 任一 `AC-5101`～`AC-5121` 无精确测试节点或节点被 skip/xfail。
- 迁移失败后数据库、配置、备份或旧服务状态无法解释或无法恢复。
- v0.5 fixture 无法升级，或升级后账户/订单/成交/持仓/模型/插件不可读。
- 安装器无法证明“先迁移后切换 current”。
- 备份未实际恢复验证，或备份包含未脱敏密钥且未限制权限。
- 质量、Mypy、布局、文档或既有 v0.5-001 验收回退。
- 发布说明缺少版本变化、备份、不可逆边界和恢复步骤。

## 11. Review 决策

1. 是否在 v0.5 发布前实现完整 L4/L5，还是先实现 L1–L3 + 手工安装器验收，L5 留到 v0.5.1。
2. 跨版本 fixture 是进入主仓库（二进制/Parquet）还是由 release CI 从已发布包生成并缓存。
3. 备份默认是否包含 `data_home`；若不包含，是否需要 UI 显式二次确认。
4. 失败安装器自动恢复数据备份，还是只保证旧数据未动并提供人工恢复命令。
5. `UNVERSIONED_LEGACY` 的 adoption 是否允许仅开发/运维显式执行，普通启动永远拒绝。
