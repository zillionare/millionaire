# 数据源契约、Provider 切换与 RC03 回归修复任务

日期：2026-12-20
范围：`release/rc03` 上的数据源契约、Provider 接入/切换、同步竞态、URL 诊断、文案与按钮。
原则：本文先记录问题分析，再给出任务清单；实施时每完成一项就把对应复选框改为 `[x]`。

## 0. 已确认的产品决策

- `millionaire` 从未正式发布，**不做旧数据迁移**；`mini-two` 只是测试部署。开发/测试环境可以重建数据。
- 最小标准数据集：
  - 必需：`calendar`、`security_list`、`bars:1d`。
  - 可选：`bars:30m`。
- 最小日线字段：
  `date, asset, open, high, low, close, volume, amount, adjust, is_st, up_limit, down_limit`。
  其它列是可选扩展，不属于最小行情数据集。
- 最小 30 分钟字段：`date, asset, open, high, low, close, volume`；`amount` 作为可选列保留，但策略不得依赖它。复权、ST、涨跌停从日线按交易日关联。
- `is_st` 允许缺失：新 Provider 没有 ST 接口时，AI 工坊必须提示“回测无法排除 ST，策略与实际投资行为可能不一致”，由用户明确选择是否继续接入。
- 除 ST 外，行情字段、日历、证券列表缺失时必须拒绝接入；30 分钟缺失允许“仅日线”接入。
- `*_status` 是旧 v0.5-002 规范里的“空值原因”元数据，不是最小行情数据集的一部分。新契约不要求、存储不依赖；未知值用 `NULL` 表示，禁止用 `0/1.0/False` 冒充未知。
- 新 Provider 通过验证且用户同意后：
  1. 先把旧数据中需要统一的 `adjust` 一次性换算到新 Provider 的基准；
  2. 再启用新 Provider；
  3. 再启动新 Provider 的 append 同步；
  4. 旧 Provider 停止写入。
- 新旧数据融合为同一份本地数据；读、写都不再区分来源。
- 复权换算只改 `adjust`；其它字段若风洞只有轻微差异且用户接受，旧行保持原值，不做转换。
- Provider 全量覆盖问题在 AI 工坊接入前就要调研：除 ST 可缺、30 分钟可选外，其余必需数据缺失就不得接入。

## 1. 问题分析

### 1.1 日线分区 schema 混用（`2478b316`）

现状：

- 旧 Tushare/BaoStock 日线写入 12 列：`date, asset, OHLCV, amount, adjust, is_st, up_limit, down_limit`。
- Provider 的 `bars:1d` 契约是 11 列，带 `price_status/turnover_*`，但没有 `adjust/is_st/limit`。
- `write_daily_bars()` 写入 16 或 18 列：11 列 + 7 个 aux/status 列。
- 同一个月分区可能被不同写入者写成 12/16/18 列。

`2478b316` 把 `pl.scan_parquet` 改成 `extra_columns="ignore", missing_columns="insert"`。Polars 以第一个文件的 schema 为准：

- 第一个文件是旧 12 列时，后面分区的新列会被静默丢弃；
- 第一个文件是宽表时，旧分区只是补 null；
- 读取结果依赖文件顺序，属于静默数据丢失。

现有测试只断言行数和某个宽分区的 `price_status`，没有断言读取结果包含全部标准列，也没有断言旧分区列不丢。

目标：

- 同一数据集只有一个物理 schema；所有分区宽度、字段、dtype 完全一致。
- 日线物理表固定为 12 列（上述最小日线字段）。
- 不再使用 `*_status` 作为日线必需列；`is_st` 可为 null，`adjust`/limit 的缺失由接入门禁和 readiness 处理。
- 扫描使用显式 schema，禁止依赖第一个文件的推断。
- 不做旧数据迁移；开发/测试库直接重建。新写入必须从第一天起就是标准 schema。

### 1.2 `*_status` 的定位

`price_status/turnover_status/st_status/limit_status/adj_status` 来自旧数据源规范，用于区分：

- `ok`：有值；
- `suspended`：停牌；
- `no_permission`：无权限；
- `unpublished`：源未发布；
- `not_applicable`：不适用。

它们不是最小行情字段，也不应该成为 Provider 接入的硬要求。新设计：

- 最小日线/30 分钟 schema 不含 `*_status`；
- 未知值写 `NULL`；
- 停牌/无成交日不生成 bar 行（没有有效 OHLCV 就不是一根 bar）；
- ST 缺失用 `is_st = NULL` 表示，读取方不得自动转成 `False`；
- 旧的独立 `st_status/limit_price/adj_factor/security_history` 数据集保留为可选/兼容数据集，但不属于新 Provider 的必需覆盖范围，也不参与新的日线合并。

### 1.3 辅助数据集只写不读

`write_aux()` 写入 `data/aux/<dataset>`，但生产 `DailyBars` 只读 `data/bars/daily`，`merge_aux()` 只在测试中使用。结果：

- Provider 的 `adj_factor/st_status/limit_price` 写完后策略看不到；
- 只切 `bars:1d` 时，新日期 `adjust` 为 null，旧代码又填成 `1.0`，前复权错误；
- `write_daily_bars()` 保留旧 aux 列，新 Provider 的因子不会更新旧行。

新设计把 `adjust/is_st/up_limit/down_limit` 放回 `bars:1d` 一根 bar 行里，消除“写 aux 但读不到”的分叉。

### 1.4 `sync_provider(assets=...)` 不生效

`assets` 只放进了 `DatasetRequest`，`_restrict()` 只按日期过滤，`_restrict_market()` 只按市场过滤。第三方 Provider 可以忽略 `assets` 返回全市场。

复现：请求 `600519.SH`，实际写入 8 只 SH、2853 行额外数据。

影响：AI Studio 的样本同步本应只写一小段，实际写全市场；既慢又污染本地数据。框架必须在落盘前强制过滤，并统计被拒绝的 asset。

### 1.5 向导 30 分钟与 catch-up 竞态（`0207a1ce`）

`data_sync_service` 是进程级单例，`run()` 发现已有任务时会把新任务标记失败。

当前顺序：

1. 核心初始化完成；
2. `_complete_first_install(catch_up=...)` 立即注册并触发 `data_maintenance_startup`；
3. 然后才 `_run_minute30_sync()` 创建 30 分钟任务；
4. 两个任务抢同一个执行槽，30 分钟任务报“已有同步任务在执行”。

补充问题：

- `_run_minute30_sync()` 默认 120 秒后返回，但后台任务仍在跑；仅交换调用顺序不够。
- `example_pool` 成功后还会接力 `all_shsz`，catch-up 必须等接力也结束。
- 向导直接选择 `all_shsz` 时没有传 `origin=MINUTE30_ORIGIN`，任务页无法识别一次性任务完成状态。

目标：等整个 30 分钟阶段（含 `example_pool → all_shsz` 接力）真正结束后，再启动 catch-up；失败也在阶段结束后启动，不能并发。

### 1.6 `ACCEPTED` 仍被 readiness 拒绝（`571e08be`）

`enable`/`sync` 允许 `PASS` 或 `ACCEPTED`，但 `readiness._provider_gap()` 写死 `record.status != "PASS"`。用户接受轻微差异后，回测 readiness 仍拒绝。

### 1.7 接受轻微差异页面 500

`studio_provider_accept` 只捕获 `ProviderRegistryError/ValueError`，`accept_provider_differences()` 抛出的 `ProviderError` 不是 `ValueError`，导致 HTTP 500。

### 1.8 URL 诊断崩溃（`a0a03d95`）

`diagnose_url()` 先调用 `redact_url()`，后者直接访问 `parsed.port`；畸形端口（`https://example.org:abc/x`、`:99999`）会抛 `ValueError`，路由未捕获，返回 500。语法校验本来能处理端口错误，但执行顺序错了。

### 1.9 文案与按钮

- `example_pool` 现在会接力 `all_shsz`，但多处仍写“仅示例标的”。
- `jobs.py` 的同步按钮使用 `q-settings-action`，违反 `docs/ui.md` 对表格次要操作的要求：`q-btn q-btn--sm q-btn--ghost`。

### 1.10 Provider 替换目前只是注册表替换

- `enable_provider()` 只改 `enabled[key]` 并记历史，不删数据、不标来源、不触发同步、不停止旧任务。
- Web 有 `/system/datasource/provider/enable` 路由，但 `provider_panel` 没有按钮/表单。
- AI Studio 提示词让模型自己 `enable_provider` + `sync_provider_sample`，没有“是否立即接入”的询问。
- 主数据管线 `DailyBars → get_data_fetcher() → MultiSourceDataFetcher` 按 `settings.data_source`/Tushare token 路由，完全不看 registry。启用扩展 Provider 后，旧内置源仍会继续写新日期。

因此真正的切换需要：

- 接入前预检覆盖率；
- 先做复权换算；
- 再启用并取消旧任务；
- 主写入路径按 registry ownership 跳过旧源；
- 新 Provider 走 append 同步。

### 1.11 复权因子统一

`qfq_adjustment/hfq_adjustment` 只使用同一 asset 在读取窗口内的因子比值，所以：

- 同一 Provider 内部整体乘常数不影响结果；
- 同一 asset 在拼接点两侧来自不同 Provider、且比值不是常数时，复权价会跳变；
- 不同 asset 各自归一化，互不影响，所以只需处理跨拼接点的 asset。

换算算法：

```text
r(t) = f_new(t) / f_old(t)
k_a  = median(r(t))                 # 每个 asset 一个乘性常数
检查 max |r(t)/k_a - 1| <= tol
旧数据改写为 f_old(t) * k_a
```

要求：

- 新 Provider 的 `adjust` 必须是按日累计、乘性因子；单次事件因子先累计展开。
- 必须有重叠窗口；没有重叠且无法全量重取时拒绝切换。
- 换算在启用新 Provider 之前完成；换算后新同步只做 append。
- 换算只改 `adjust`；其它字段不动。
- 记录每个 asset 的重叠天数、`k_a`、最大残差、改写行数、连续性检查结果。

### 1.12 日历/证券列表写路径缺失

`provider_sync._write_dataset()` 目前把 `calendar`、`security_list`、`bars:30m` 标成 `not_writable`。新契约要求前三者（日历、证券列表、日线）必须可接入，30 分钟可选但若提供也应能写入。

需要：

- `calendar` 的 provider 帧合并写入 `data/calendar.parquet`，不能整表覆盖导致历史截断；
- `security_list` 合并写入 `data/stock_list.parquet`；
- `bars:30m` 写入分钟存储，读取时按交易日关联日线 `adjust/is_st/up_limit/down_limit`；
- 写入前做 schema/dtype/主键校验。

## 2. 任务规划

### A. 契约与 schema

- [x] A1. 重定义 `DatasetId` 与核心/可选数据集：核心为 `calendar/security_list/bars:1d`，可选为 `bars:30m`；旧的 `st_status/limit_price/adj_factor/security_history` 保留为兼容/可选，但不要求新 Provider 覆盖。
- [x] A2. 重定义 `bars:1d` schema 为 12 列；`bars:30m` 为 `date, asset, OHLCV, amount(可选)`；移除日线/30 分钟的必需 `*_status` 列。
- [x] A3. 更新校验：`bars:1d` 必需列、dtype、主键、OHLC/成交量/额/因子/limit 数值域；`is_st` 允许 null；不再要求 status 枚举。
- [x] A4. 更新风洞 L2/L3 与样本读取：样本 `bars:1d` 在读取时从旧样本的 adj/limit/st 组装成 12 列，避免依赖旧 status 列；保持样本 manifest 校验不变。
- [x] A5. 更新 `scope.py`/`provider_request_plan.py`，新 schema 下按市场/资产/日期生成请求。

### B. 存储与读取

- [x] B1. `write_daily_bars()` 固定写 12 列；所有写入者（旧 fetcher、Provider、测试）统一投影；缺列补 null，但写出前必须通过契约校验。
- [x] B2. `DailyBars` 读取使用显式 12 列 schema；禁止 `extra_columns="ignore"` 静默丢列；对不合约分区报清晰错误，而不是静默降级。
- [x] B3. `DailyBars._normalize_bar_schema()` 删除 `adjust=1.0`、`is_st=False` 的未知值填充；缺因子/缺 ST 保持 null，由 readiness/策略处理。
- [x] B4. `bars:30m` 固定 8 列存储；读取时按交易日关联日线 `adjust/is_st/up_limit/down_limit`；日线缺失时明确报缺口，不伪造 1.0/False/0。
- [x] B5. 实现 `calendar`/`security_list` 的 Provider 写入（按主键合并、原子写、保留历史）。
- [x] B6. 保留旧 aux 数据集代码为可选兼容路径，但新日线流程不再依赖 `write_aux/merge_aux`；相关测试明确标注 deprecated。

### C. Provider 同步与验收

- [x] C1. `sync_provider` 支持 `bars:1d`、`bars:30m`、`calendar`、`security_list` 的写入；移除这些数据集的 `not_writable`。
- [x] C2. `sync_provider(assets=...)` 在框架侧强制过滤，统计 `refused_assets`，不依赖 Provider 自觉。
- [x] C3. 接入前覆盖率预检：必需 `calendar/security_list/bars:1d`；`is_st` 缺失只警告；`bars:30m` 缺失允许仅日线；其它必需缺失拒绝。
- [x] C4. readiness：核心数据集改为三个；`ACCEPTED` 与 `PASS` 同等可用；ST 缺失给出明确 warning/gap，不静默当 False。
- [x] C5. 风洞/注册/启用链路适配新 schema；`ProviderError` 在 Web 接受页正确显示。

### D. 复权换算与切换事务

- [x] D1. 新增 Provider 预览读取：在启用前读取新 Provider 的重叠窗口 `bars:1d`，只做校验/换算，不落盘。
- [x] D2. 实现按 asset 的 `k_a` 估计、残差检查、旧 `adjust` 改写、连续性校验和审计报告。
- [x] D3. 实现切换事务：预检 → 因子换算 → 启用新 Provider → 取消旧同步任务 → 启动 append 同步 → 验证/失败回滚。
- [x] D4. 同步任务记录 Provider 归属，取消旧任务时不会误杀其它任务；切换任务持久化、可查询、可重试。
- [x] D5. 主数据管线按 registry ownership 路由：已由扩展 Provider 覆盖的必需数据集不再由内置源写入；新 Provider 走增量/append 同步。

### E. AI Studio 与 Web 入口

- [x] E1. 修改 Provider 提示词/工具：注册后不自动 enable/sync；由页面询问“立即接入/稍后”。
- [x] E2. AI Studio 完成面板：立即接入、稍后；ST 缺失警告；必需数据缺失时禁止接入并说明原因。
- [x] E3. 系统维护 → 数据源 → 自定义数据源：为 `registered` Provider 增加“接入/切换”按钮（ghost 样式），复用同一预检/切换服务。
- [x] E4. 切换进度/状态展示；避免重复提交；失败显示可操作原因。

### F. 回归修复

- [x] F1. 0207a1ce：30 分钟阶段（含 all_shsz 接力）完成后才启动 catch-up；补齐 `origin`，任务页状态正确。
- [x] F2. 571e08be：`assets` 过滤、`ACCEPTED` readiness、接受页 `ProviderError`。
- [x] F3. a0a03d95：`redact_url` 端口异常、`diagnose_url` 先校验、路由兜底。
- [x] F4. 文案：`example_pool` 改为“示例标的（完成后后台补齐全部沪深）”。
- [x] F5. 按钮：表格同步按钮改为 `q-btn q-btn--sm q-btn--ghost`，运行中禁用态同样保持 ghost。

### G. 测试、文档与验收

- [x] G1. 契约/存储单测：12 列日线、8 列 30 分钟、显式 schema 读取、缺列/宽表不再静默丢列。
- [x] G2. Provider 同步单测：assets 过滤、calendar/security_list/bars 写入、覆盖率门禁、ST 警告。
- [x] G3. 复权换算单测：乘性常数、残差拒绝、拼接点连续性、失败不改数据。
- [x] G4. 切换/竞态/URL/UI 测试：立即接入、稍后入口、catch-up 顺序、畸形端口、按钮样式。
- [x] G5. 文档：`docs/data-providers.md`、`docs/initialization.md`、`docs/design/data_service.md`、`docs/ui.md`、AI 开发文档同步新契约。
- [x] G6. 验证：目标测试、全量单测、`python -m scripts.artifact_paths --check-layout`、`git status --short`。
