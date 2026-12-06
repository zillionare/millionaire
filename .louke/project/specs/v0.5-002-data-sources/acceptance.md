# 最小量化数据集与多 Provider 无损接入 — 验收标准（Acceptance Criteria）

- 状态：实施验收标准；实际执行结果见[夜间进度](../../reviews/2026-11-24/PROGRESS.md)及对应提交的 CI。
- 规范来源：[主规格](spec.md)、[接口契约](interfaces.md)、[测试计划](test-plan.md)。

## 1. 验收总表

| AC 编号 | 对应需求 | 验收判定标准 |
| --- | --- | --- |
| AC-5201 | FR-5201 | 六项核心与两个可选数据集各有独立 Protocol，`ProviderDatasetPorts` 把单一 `read` 适配成分数据集视图；对只声明 `st_status` 的 Provider 请求 `bars:1d` 返回结构化 `NOT_SUPPORTED`（退出码 `2`），不返回伪造数据，也不因此拒绝该 Provider 的 `st_status` 能力。 |
| AC-5202 | FR-5201 | 一个 Provider 只声明 `st_status`、另一个只声明 `bars:1d` 时，两者都能独立通过风洞并注册；系统级完整性检查能指出还缺哪些核心数据集，且不把“只提供一项”判为不合法。 |
| AC-5203 | FR-5202 | 对 `limit_price` 缺失行，标准存储写 `up_limit=NULL, limit_status="unpublished"`，读取方返回“未知”而不是 `0.0`；对 `adj_factor` 缺失写 `adjust=NULL, adj_status="no_permission"`，读取方不返回 `1.0`；对 `is_st` 未知写 `NULL`，不返回 `False`；停牌行保留并带 `price_status="suspended"`，全天缺 bar 的交易日表现为缺行。 |
| AC-5204 | FR-5202 | 单位校验：把成交量按“股”提交的 Provider 被 L1/L2 判 `FAIL` 并提示“成交量疑似单位为股”；把成交额按“万元”提交被判 `FAIL`；正确按手/千元提交则 `PASS`。非法 `*_status` 取值或被额外列不被误判（扩展列放行）。 |
| AC-5205 | FR-5202 | `security_list` 的 `securities_on(d)` 返回 `list_date <= d` 且（`delist_date` 为空或 `d < delist_date`）的全部证券；对“2022 年正常、2024 年退市”的样本，查询 2022 年仍返回该证券，退市日后不返回；`list_status="P"` 未退市的证券在上市状态内。 |
| AC-5206 | FR-5202 | 30 分钟只有一个 `date` 列（带时区 `Datetime`），按收盘时刻解释：10:00 bar 的 `date` 为 `10:00+08:00`，所属交易日为当日；11:30 与 13:30 之间不生成 bar；提前收盘日按 `close_time` 判缺槽，不伪造 bar；市场代码映射 `SH↔SSE`/`SZ↔SZSE`/`BJ↔BSE` 在 L3 的“日线日期 ⊆ 日历”校验中生效。 |
| AC-5207 | FR-5203 | 在 `provider_dir` 放入语法错误、导入异常、缺声明、非法 `provider_id`、与已有 `provider_id` 重复、指向源码树的文件各一份，加一个合法 Provider：服务正常启动，坏文件各自产生准确的结构化跳过诊断，合法 Provider 可用。 |
| AC-5208 | FR-5203 | `register` 在风洞 `FAIL` 时被拒（退出码 `3`），在 `INCONCLUSIVE`/`STALE`/`UNVERIFIED` 时被拒（退出码 `4`），注册表不写入；`PASS` 后注册成功，`registry.json` 记录 `source_hash`/`sample_version`/`checker_version`/`fingerprint`。修改 Provider 源码或样本集版本后，原记录自动变 `STALE`。 |
| AC-5209 | FR-5203 | 同一（数据集, 市场, 周期）启用第二个 Provider 时必须显式替换并写 `enable_history`；同一市场的两个 Provider 不会同时出现在 `enabled`；不同市场可分别启用且互不覆盖；没有自动回退。 |
| AC-5210 | FR-5204 | 合法 Provider 的 L1/L2/L3 全部 `PASS`，报告包含实际比较区间、行数、交易日数、已见 case 与缺失 case；低于该数据集的行数/交易日下限或关键 case 未命中时判 `INCONCLUSIVE`（退出码 `4`），`calendar`/`security_list` 按各自下限判定而非统一 200 行。 |
| AC-5211 | FR-5204 | 注入四类坏 Provider——价格四舍五入到 1 位小数、成交量按股、缺失填 0、用当前快照回填历史 ST——风洞均判 `FAIL`（退出码 `3`），并输出 `dataset/asset/date/field/expected/got/case` 与提示。 |
| AC-5212 | FR-5204 | 复权因子不做数值比对：两个 Provider 的 `adjust` 数值不同但各自自洽（有值为正、缺失可区分、重复一致）时都判 `PASS`。 |
| AC-5213 | FR-5204 | 风洞在隔离子进程中运行，Provider 进程的环境与工作目录不含样本路径（尝试读取样本目录失败且不改变判定）；L3 抽样日期不在样本集内；静态扫描拒绝 Provider 源码引用样本路径，也拒绝单个字面量集合/字典/元组超过 50 项。 |
| AC-5214 | FR-5205 | `millionaire sample install` 校验 manifest 的 `sha256` 与行数后复制到 `<app_config_dir>/samples/<version>/`；重复执行幂等；篡改任一文件后安装被拒绝且不留下半成品。 |
| AC-5215 | FR-5205 | 样本集包含近期层与历史层，每行带 `case` 与 `layer`；近期层覆盖 §FR-5205 列出的全部 case（含 `limit_30pct`、`lunch_edge`、`listed`、`delisted`、`delisting_period`），历史层覆盖 2016 熔断提前收盘、2020-08-24 创业板改制、已退市、改名；声明 `security_history` 时含 `rename`/`code_change`/`suspended_listing`；每个文件 ≤ 500 KB。**北交所部分为 v0.5 已知限制（D-37）**：`bars:1d` 仅声明北交所时样本缺 `suspended`/`resumed`，该格判 `INCONCLUSIVE` 属预期；沪深与 `SH+SZ`/`SH+SZ+BJ` 组合已覆盖。 |
| AC-5216 | FR-5206 | `provider init/check/register/sync/list/enable` 与 `sample install` 在 `--json` 下均输出合法标准 JSON（无 `NaN`/`Infinity`、无 token 明文），退出码严格符合[接口契约 §4.3](interfaces.md#43-退出码)；`sync` 输出写入行数、跳过原因与剩余缺口；`not_supported` 走 `2`，`schema_mismatch` 走 `3`；`provider enable` 的 `--dataset` 与 `--interval` 不一致时报参数错误 `2`。 |
| AC-5217 | FR-5207 | 工作台以 `artifact_kind=data_provider` 复用因子工坊会话内核：轮次、取消、最多 3 轮修复、证据卡片、指纹徽章可用；会话不可中途切换 `artifact_kind`；工具集不含任意 Shell 或任意 URL 抓取；token 不出现在模型上下文。 |
| AC-5218 | FR-5208 | 初始化向导“数据准备”步骤提供 `example_pool`（默认）/`all_shsz`/`none` 三档；`example_pool` 只下载本规格固定的 `EXAMPLE_POOL_30M` 最近 1 年（不依赖 v0.5-003 是否存在）；`all_shsz` 为后台任务并展示 BaoStock 剩余预算、进度与北交所提示；`none` 后 30 分钟策略页显示补齐入口。**2026-11-26 维护者修订，见 D-44**：`all_shsz` 改为“后台任务并展示进度与北交所提示”；BaoStock 剩余预算展示记为 v0.6（BaoStock 无公开额度接口，只能本地计数）。 |
| AC-5219 | FR-5209 | `skills/millionaire-provider-authoring/SKILL.md` 存在且命令与实际 CLI 一致；按 Skill 指引驱动端到端脚本（init → check 拦截坏实现 → 修复重检 `PASS` → register → sync）闭环通过；Skill 明确禁止修改阈值、容差与样本集。 |
| AC-5220 | FR-5210 / FR-5215 | 单数据集 Provider（只声明 `st_status`）可在日线缺行时写入 `data/aux/st_status/` 并成功 `sync`；日线存在时同时写日线分区列；读取层按 `(date, asset)` 左连接且优先级为日线列 > aux；BaoStock 不声明 `limit_price` 能力，被请求时返回 `NOT_SUPPORTED`（不返回零值，也不返回带状态值的空表）；内置 Provider 的 `adjust`/`limit`/`is_st` 缺失不再填 `1.0`/`0.0`/`False`。 |
| AC-5221 | FR-5214 | 回测/研究启动前，若所需核心数据集缺启用 Provider 或本地无覆盖，明确拒绝并给出补齐入口；策略声明 `REQUIRED_DATASETS` 缺失时运行前提示；按市场路由时，某市场无启用 Provider 立即失败并指出市场，不静默改源或跳过证券。 |
| AC-5225 | FR-5215 | 内置 Tushare/BaoStock Provider 经 `ProviderDatasetPorts` 暴露并声明真实覆盖；离线录制夹具跑完整 L1/L2/L3 得 `PASS`；BaoStock 不声明 `limit_price`、被请求时 `NOT_SUPPORTED`；Tushare 声明六项核心并真实覆盖沪深北。真实源证据只在 `tests/live`。**v0.5 已知限制（D-37）**：内置 Tushare 适配器在**仅北交所** `bars:1d` 上无法产出 `suspended`/`resumed`（Tushare `daily` 停牌日无行，BaoStock 无北交所覆盖），该格判 `INCONCLUSIVE` 属预期，本条在 BJ-only 上不成立；沪深与 `SH+SZ`/`SH+SZ+BJ` 组合仍须完整 `PASS`。 |
| AC-5226 | FR-5211 | 九类错误各自映射到固定 `diagnostics[].code` 与退出码：`not_supported`→2、`schema_mismatch`→3、其余→4（小输入 `timeout`→3）；`no_permission` 不表现为空数据，`empty_response` 不表现为 `PASS`；密钥信息脱敏。 |
| AC-5227 | FR-5206 | `provider sync` 拒绝未注册或非当前 `PASS` 的 Provider（退出码 4）；`--dataset`/`--market` 限定时不覆盖其它 Provider 启用的键（输出 `not_enabled`）；`security_list`/`calendar` 的 `--start/--end` 只过滤返回行，不改变全量快照语义。 |
| AC-5228 | FR-5213 | 新增文档 `docs/data-providers.md` 与 `docs/data-wind-tunnel.md`，`mkdocs.yml` 收录；文档区分“已实现/计划”，CLI 示例与实际命令一致；`docs/SQEP.md` 的 30 分钟列与缺失语义说明已同步。**测试覆盖口径说明（D-51，2026-12-03）**：现有测试证据仅机械检测本地死链/破图（`tests/quality/test_v05_release_surface.py`），`mkdocs build --strict` 零警告、CLI 示例一致性、“已实现/计划”区分等语义性要求目前没有被任何自动化测试真正断言——这是沿用已久的覆盖缺口，不是本次改动引入的，但本次顺带记录以免被误读为已自动化保障。 |
| AC-5222 | FR-5212 | “系统设置 → 数据源”按（数据集, 市场, 周期）展示当前启用 Provider 与五态徽章；启用/替换与 CLI 共享同一服务函数并写同一份 `registry.json`；非当前 `PASS` 的 Provider 不可启用；页面不显示 token、不提供编辑源码。 |
| AC-5223 | NFR-5201～5206 | 全量离线测试通过；风洞、注册、同步、样本安装不依赖网络；`python -m scripts.check_quality`、`python -m mypy quantide`、`python -m scripts.artifact_paths --check-layout` 与 `git diff --check` 通过；无新增 `noqa`/`type: ignore`/`pragma: no cover`，未改阈值。 |

## 2. 阻断判定原则

- 任一 `AC-5201`～`AC-5228` 出现空测试、skip、xfail、用生产被测函数自证 oracle、或修改既有门禁阈值，视为未通过。
- 风洞判定的逐字段比较不适用“浮点金额容差豁免”：价格、涨跌停、成交量按精确相等（`1e-9`），只有成交额允许 `1e-6` 相对误差。
- 真实源（Tushare/BaoStock）在线 PASS 不作为离线门禁条件；离线门禁只用样本集与录制夹具。真实源证据在 `tests/live` 单独记录。

## 3. 与既有门禁的关系

- 本规格不放宽 `v0.5-001` 的任何门禁；普通因子准入仍只阻断 `FAIL`，本规格的 Provider `register` 门禁（必须当前 `PASS`）是有意更严格的独立门禁。
- 样本集体积受 `check-added-large-files` 约束，不得通过 pre-commit 排除规则绕过。
