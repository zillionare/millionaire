# 最小量化数据集与多 Provider 无损接入 — 主规格（Spec）

- **Spec ID**：`v0.5-002-data-sources`
- **状态**：`Draft for implementation`。本文把[用户故事](story.md)（2026-11-23 定稿）转成可执行合同；实现进度见[夜间进度](../../reviews/2026-11-24/PROGRESS.md)，自行拍板的决定见[DECISIONS](../../reviews/2026-11-24/DECISIONS.md)。
- **创建日期**：2026-11-24
- **关联文档**：[用户故事](story.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。
- **上游依赖**：`v0.5-001` 的因子风洞、受控子进程、AI 工坊会话内核与指纹徽章；`v0.4-001` 的审计报告模型。下游为 `v0.5-003` 的 `bars:30m` 可选数据集、策略所需数据集声明与工作台 `artifact_kind` 内核。

## 1. 目标与强约束边界

本规格把“六项最小数据集 + 分数据集 Provider + 数据风洞”固化为可执行契约。实施必须遵守：

1. **不分发行情数据**：仓库与安装包只包含 §5 的验收样本集（少量品种、离散时间点、明文 parquet、单文件 ≤ 500 KB），它是代码正确性夹具，不是连续行情；不得把它接入回测净值、不得声称它是数据源。
2. **零精度损失与缺失有语义**：标准存储用 `NULL` 表示未知，用 `*_status` 枚举列区分原因；禁止把未知写成 `0`、`1.0`、`False`。任何 Provider 接入路径都不得四舍五入价格、截断成交量/成交额、改写交易日或用当前快照回填历史。
3. **单一启用、不做回退**：每个（数据集, 市场, 周期）同时只启用一个用户选定的 Provider；本版不做优先级回退、热切换、自动换源。
4. **同一把尺子**：内置 Tushare/BaoStock Provider 与用户/AI 编写的 Provider 走同一套 L1/L2/L3 检验、同一套判定与同一份样本集；`register` 只接受当前指纹 `PASS`。
5. **离线可验证**：风洞、注册、同步、CLI 与样本安装全部可在断网下用样本集/夹具跑通；联网只用于生成样本集与 `tests/live` 的周期性真实源冒烟。
6. **密钥不入库**：Provider 所需 token 只经沙箱环境变量注入，不写进仓库、日志、JSON 输出、错误信息、提交信息或本规格文档。
7. **质量门禁不退坡**：遵守 `docs/quality.md` 的复杂度、重复度、行宽、文件规模与覆盖率要求；不新增 `noqa`/`type: ignore`/`pragma: no cover`，不改阈值。
8. **不重写消费方**：回测、因子、撮合与 30 分钟视图继续消费同一套标准数据；本规格只补齐缺失语义列、数据集声明与路由拦截，不重写消费逻辑。

## 2. 编号约定

- 功能需求 `FR-5201`～`FR-5215`，非功能需求 `NFR-5201`～`NFR-5206`，验收标准 `AC-5201`～`AC-5228`。
- 引用上游需求带规格前缀，如 `v0.5-001 FR-5002`。
- 数据集规范 ID 与 story §10.6 一致：核心 `calendar`、`security_list`、`bars:1d`、`st_status`、`limit_price`、`adj_factor`；可选 `bars:30m`、`security_history`。`daily_basic`、`index_*` 不属于最小集。

## 3. 功能需求（Functional Requirements）

### FR-5201：数据集规范 ID、分数据集端口与能力声明

1. 每个数据集一个独立的小 Protocol（`quantide/data/datasets/ports.py`），不做一个“什么都能取”的大端口：
   - `CalendarProviderPort.read_calendar(request) -> pl.DataFrame`
   - `SecurityListProviderPort.read_security_list(request)`
   - `BarsProviderPort.read_bars(request)`（`bars:1d` / `bars:30m` 共用，按 `interval` 区分）
   - `StStatusProviderPort.read_st_status(request)`
   - `LimitPriceProviderPort.read_limit_price(request)`
   - `AdjustFactorProviderPort.read_adjust_factor(request)`
   - `SecurityHistoryProviderPort.read_security_history(request)`
2. 插件只导出**一个** `read(request: DatasetRequest) -> pl.DataFrame` 分发函数；框架用 `datasets/ports.py` 的 `ProviderDatasetPorts` 把 `read` 适配成上述分数据集视图，按 `request.dataset` 分发。这样既保留“按数据集声明与隔离校验”的端口粒度，又不要求 Provider 作者写七个入口。适配层对未声明的（数据集, 市场, 周期）直接抛 `NotSupportedError`，不进入 Provider 代码。
3. 每个 Provider 必须声明 `DatasetCapability`（每个数据集一条，`ProviderPlugin.capabilities` 是它的元组）：数据集、市场（`SH`/`SZ`/`BJ`）、证券类型、周期、日期范围、字段、单位、时区、PIT 语义、限频与权限前提。声明是风洞比较范围的唯一依据，必须与实际返回一致。
4. 市场代码统一：能力声明与启用配置用 `SH`/`SZ`/`BJ`；日历 `exchange` 列用 `SSE`/`SZSE`/`BSE`；映射固定为 `SH↔SSE`、`SZ↔SZSE`、`BJ↔BSE`，在 `schema.py` 内单点定义，L3 的“日线日期 ⊆ 日历”按该映射校验。
5. 无数据时返回**带标准列的空表**，不返回 `None`、不抛未分类异常；未声明的能力被请求时返回结构化 `NOT_SUPPORTED` 诊断，不得伪造数据。
6. 一个 Provider 可以声明多个数据集（如 Tushare 同时声明六项），也可以只声明一项（如只提供 `st_status`）；缺少其它数据集不影响其合法性，也不会被注册流程拒绝。

### FR-5202：标准 schema、单位、时间语义与缺失语义

1. 六项核心数据集与两个可选数据集的标准列、dtype、主键与单位见[接口契约 §1](interfaces.md#1-数据集规范与标准-schema)。实现集中在 `quantide/data/datasets/schema.py`，任何读取方不得各自定义列。
2. 单位固定：价格为元；成交量为手（1 手 = 100 股）；成交额为千元；换手率为百分数（`3.21` 表示 3.21%）。Provider 在转换时校验单位，不允许“股当手”“万元当千元”。
3. 时间语义固定：日线 `date` 为交易日（交易所当地日期）；30 分钟**只有一个** `date` 列，类型为带 `Asia/Shanghai` 时区的 `Datetime`，值是 bar **收盘时刻**（`10:00` 表示 09:30–10:00），所属交易日由该时刻的日期部分导出，不另设 `dt` 列（与既有 `MinuteBars`/`STANDARD_MINUTE_BAR_COLUMNS` 一致，见 DECISIONS D-10）。交易日历以 `exchange` 维度记录，提前收盘写入 `close_time` 与 `is_early_close`，不得把提前收盘当缺槽。
4. 缺失语义固定：值未知 → `NULL`；原因写入 `*_status` 枚举列，取值仅 `ok`/`suspended`/`no_permission`/`unpublished`/`not_applicable`。读取层把 `*_status != ok` 视为未知，不得回填默认值。
5. 停牌语义：停牌日**保留行**并标 `price_status="suspended"`，不删除行、不造平盘价、不伪造零价；`volume` 为供应商给出的真实值（通常 `0`），不得改写。全天无任何 bar 的交易日是“缺行”，与“有 bar 但零成交”不同，读取层与完整性检查必须能区分。
6. `security_list` 只回答“是否处于上市状态”，`securities_on(d)` 返回 `list_date <= d` 且（`delist_date` 为空或 `d < delist_date`）的全部证券，已退市证券必须完整返回；`name`/`pinyin` 仅为展示用当前值，不得用于历史过滤。
7. 复权因子只校验自洽性（有值为正、缺失可区分、重复转换一致），**不与样本集或其它 Provider 做数值比对**。
8. 扩展列：L1 对**额外列**放行（不判 `FAIL`）；标准列缺失、dtype 不符或 `*_status` 非法一律 `FAIL`。Provider 可携带 `source`/`published_at`/`collected_at` 等扩展列，读取方不得依赖其存在。

### FR-5203：统一 Provider 注册与启用

1. Provider 以单文件插件形式放在用户 Provider 目录（`provider_dir`，默认 `<app_config_dir>/providers/`，路径校验拒绝源码树内部），导出 `PROVIDER_PLUGIN`（见[接口契约 §2](interfaces.md#2-provider-插件契约)）。
2. 注册流程：`check`（风洞）→ `register`（仅接受当前指纹 `PASS`）→ 用户在配置中按（数据集, 市场, 周期）选择启用。注册结果持久化到 `<app_config_dir>/providers/registry.json`，升级/卸载保留。
3. 启用键是**单市场原子键** `dataset|market|interval`（非行情数据集 `interval` 用 `-`）。同一键已有启用 Provider 时，新的启用请求必须显式替换并写入旧值审计记录；不同市场是不同键，可分别启用。不得静默并存或自动回退。
4. Provider 代码不得在 Web 主进程直接执行：发现、校验、采集一律经受控子进程（复用 `quantide.service.process_runner.run_isolated`），带超时、内存预算与取消。
5. 注册表写入使用文件锁 + 指纹比较交换（compare-and-swap）：两个进程并发注册同一 `provider_id` 时，后写者必须重新校验当前源码指纹，指纹不一致则拒绝写入，不得把旧结论覆盖成新 `PASS`。
6. 发现阶段容错：语法错误、导入失败、缺声明、非法 `provider_id`、重复 `provider_id`、路径逃逸分别产生结构化跳过诊断，不得使服务崩溃。

### FR-5204：数据风洞（L1/L2/L3）与五态判定

1. **L1 契约**：列名与 dtype、主键唯一、按主键有序、空结果带标准列、`*_status` 取值合法且与数值列空值一致、单位抽查（价格为正、成交量非负）、扩展列放行、未声明能力返回 `NOT_SUPPORTED`。
2. **L2 样本比对**：只在“样本集 ∩ 声明覆盖范围”内逐行逐字段比较。容差见[接口契约 §3.3](interfaces.md#33-容差)：价格与涨跌停**精确相等**（绝对值 ≤ 1e-9，不做 0.01 取整放宽），成交量换算为手后精确相等，成交额相对误差 ≤ 1e-6，`name`/`pinyin` 不比，复权因子不比数值。
3. **L3 不变量**：在样本集之外的随机日期上检查 `high >= max(open, close)`、`low <= min(open, close)`、有限价时 `down_limit <= close <= up_limit`、日线日期 ⊆ 日历、`adjust > 0`、同一请求重复取数逐位一致；同时存在 `bars:30m` 时检查当日聚合与日线一致（首根 open、末根 close、high/low 极值、volume 求和），该项初期为**警告级**，记入报告但不单独判 `FAIL`。**2026-11-26 维护者修订，见 D-42**：聚合一致性判定改为——首根 open / 末根 close 对日线相等（容差 0.5 个最小价位）；`high`/`low` 只要求包含关系（`max(high_30m) <= high_1d`、`min(low_30m) >= low_1d`），不要求相等；`volume`/`amount` 求和相对误差 ≤ 2%；一边停牌另一边有成交记差异。整项仍为 `WARN`。
4. **判定**：交集内全部一致且行数与关键 `case` 覆盖达到下限 → `PASS`；交集过小或关键类别未覆盖 → `INCONCLUSIVE`；任一不一致 → `FAIL`；代码、声明或样本集版本变化导致旧结论失效 → `STALE`；从未检验 → `UNVERIFIED`。下限按数据集分别定义，见[接口契约 §3.4](interfaces.md#34-判定阈值与覆盖下限)。
5. **诊断**：失败逐条输出 `dataset / asset / date / field / expected / got / case` 与提示（如“价格被舍入到 1 位小数”“成交量疑似单位为股”“疑似用当前名称回填历史 ST”），按首个差异优先排序。
6. **防硬编码**：检验在隔离子进程运行；Provider 进程的环境变量与工作目录都不包含样本目录，样本路径只存在于校验器父进程；L3 使用样本集之外的日期；静态扫描（AST）拒绝两类：① 字符串字面量包含样本目录名或 `samples/v1` 路径片段；② 单个 `set`/`dict`/`tuple`/`list` 字面量元素超过 50 项（字段映射表应按数据集拆成多个小表）。阈值与规则在 `quantide/data/datasets/static_scan.py` 单点定义并纳入 `checker_version`。
7. 内置 Tushare/BaoStock Provider 通过同一风洞；离线验收用录制夹具，真实源小样本只在 `tests/live`（`live_data` marker）执行。

### FR-5205：验收样本集与 `millionaire sample install`

1. 样本集随仓库提供，位于 `quantide/assets/samples/v1/`，按数据集分文件（`calendar.parquet`、`security_list.parquet`、`bars_1d.parquet`、`bars_30m.parquet`、`st_status.parquet`、`limit_price.parquet`、`adj_factor.parquet`、可选 `security_history.parquet`），附 `manifest.json` 记录 `sample_version`、每文件 `sha256`、行数、区间、层级与 case 清单。
2. 每行带 `case` 与 `layer`（`recent` / `history`）标签。近期层覆盖每年都会出现的情形；历史层覆盖 2016 年熔断提前收盘、2020-08-24 创业板 20% 改制、已退市证券、改名证券。完整 case 集合见[接口契约 §8](interfaces.md#8-样本集-manifest-契约)，近期层必须包含 `ex_dividend`、`st_on`、`st_off`、`limit_20pct`、`limit_30pct`（创业板/科创板 20% 与北交所 30% 分别标注）、`ipo_first_day`、`suspended`、`resumed`、`holiday_edge`、`listed`、`delisted`、`delisting_period`、`lunch_edge`（30 分钟午休边界）。
3. `millionaire sample install [--json] [--force]` 把样本集校验并复制到 `<app_config_dir>/samples/<sample_version>/`，幂等、可重复执行；校验失败拒绝安装且不留下半成品。
4. 样本集纳入 Provider 指纹：指纹包含 `sample_version` **与** manifest 的文件哈希摘要（见[接口契约 §2.5](interfaces.md#25-指纹)）。`sample_version` 或任一文件 `sha256` 变化，旧 `PASS` 自动变 `STALE`；仅改文件名不改内容不影响判定，篡改内容即使版本号不变也会变 `STALE`。
5. 单文件 ≤ 500 KB，不触发 `check-added-large-files`；超限时精简行数或按年份拆分，不得绕过门禁。

### FR-5206：Provider CLI 与 JSON 契约

```bash
millionaire provider init my_st --dataset st_status --market SH,SZ [--dir PATH] [--json]
millionaire provider check my_st [--json]
millionaire provider register my_st [--json]
millionaire provider sync my_st --start 2024-01-01 --end 2024-12-31 [--json]
millionaire provider list [--json]
millionaire provider enable <provider_id> --dataset st_status --market SH --interval - [--json]
```

1. 所有命令支持 `--json`，输出沿用 `v0.5-001` 的稳定信封（`schema_version`、`command`、`ok`、`status`、`exit_code`、`fingerprints`、`data`、`diagnostics`），非有限浮点编码为 `null`，不输出任何 token。
2. 退出码：`0` 成功/`PASS`；`2` 参数、路径或契约错误（含 `NOT_SUPPORTED`）；`3` 风洞 `FAIL`；`4` 证据不足或失效（`INCONCLUSIVE`/`STALE`/`UNVERIFIED`）。
3. `register` 在非当前指纹 `PASS` 时拒绝：风洞为 `FAIL` 时退出 `3`，`INCONCLUSIVE`/`STALE`/`UNVERIFIED` 时退出 `4`，并给出原因与修复入口，不得降级为“警告后注册”。
4. `sync` 只允许**已注册且当前指纹 `PASS`** 的 Provider；未注册或 `STALE` 时退出 `4` 并提示先 `check`/`register`。
5. `sync` 支持 `--dataset`（可重复）与 `--market`（可重复）限定范围，默认同步该 Provider 声明的全部（数据集, 市场）。写入只覆盖这些（数据集, 市场）在启用表中归属于该 Provider 的键；若请求范围包含由**其它** Provider 启用的键，`sync` 拒绝该键并输出 `not_enabled` 诊断，不覆盖别人的数据。
6. `sync` 按 Provider 声明范围与请求区间增量写入标准存储，输出写入行数、跳过原因与剩余缺口；不得把未覆盖区间标记为已覆盖；供应商错误按 §FR-5211 分类出现在 `diagnostics[].code`。
7. `security_list`、`calendar` 是区间/快照型数据集：`--start`/`--end` 只用于筛选该 Provider 返回行中落在区间内的记录，不改变“全量快照”的语义；Provider 未声明 `start` 时按请求区间过滤。

### FR-5207：AI 工作台复用（`artifact_kind`）

1. 把 `v0.5-001` 的 AI 工坊会话内核抽成与工件类型无关的会话层（轮次、取消、最多 3 轮自动修复、证据卡片、指纹徽章），以 `artifact_kind = factor | data_provider` 选择模板、工具集与门禁；同一会话不得中途切换类型。
2. `data_provider` 工具集：`write_provider_plugin`、`run_provider_wind_tunnel`、`register_provider`、`sync_provider_sample`；不提供任意 Shell、任意路径读写或任意 URL 抓取。
3. Provider token 经沙箱环境变量注入，模型上下文只见变量名；允许联网时限于声明域名；工具调用有超时与限频。
4. 不重做界面：数据源工坊复用因子工坊的页面骨架与阶段卡片，仅替换文案、模板与结论卡片字段。

### FR-5208：初始化向导的 30 分钟线三选项

1. “数据准备”步骤在核心数据集之外列出当前 Provider 可提供的可选数据集；`bars:30m` 提供三档：
   - `example_pool`（默认勾选）：只下载示例标的池、最近 1 年；
   - `all_shsz`：后台任务下载全部沪深标的，不阻塞向导完成，页面展示 BaoStock 当日剩余请求预算、进度与预计耗时，中断后按已有覆盖增量续传，并明确提示北交所不在覆盖内；
   - `none`：不下载，30 分钟策略页显示“缺少 30 分钟数据”及补齐入口。
2. 示例标的池由本规格在[接口契约 §7](interfaces.md#7-初始化向导-30-分钟线契约)固定（30 只沪深标的），`v0.5-003` 的 `LightGBM30mStrategy` 默认池直接引用同一常量，不在下游重复定义。这样本规格可独立交付与验收。
3. 选择持久化到配置；三档之外不新增第四种语义（例如不得“默认全市场”）。
4. 可选数据集缺失不得阻断核心数据集初始化完成。

### FR-5209：官方 Provider 编写 Skill

1. 新增 `skills/millionaire-provider-authoring/SKILL.md`，包含：端口与声明模板、字段/单位/时间/缺失语义清单、样本集与风洞命令、诊断阅读顺序、常见错误（股当手、万元当千元、bar 时间戳用起点、当前快照回填历史、缺失填 0）。
2. 纪律与因子 Skill 一致：不得修改检验阈值、容差或样本集；`FAIL` 时先读第一条差异再修复；声明覆盖必须与实际一致；改动代码即 `STALE` 需重检。
3. `docs/ai-development.md` 增加挂载说明；Skill 中的命令与实际 CLI 保持一致。

### FR-5210：标准存储写入与既有消费方衔接

1. **Provider 传输 schema 与本地存储 schema 分离**：各数据集的独立 schema 是端口/传输契约；本地标准存储保持 story §3.3 的合并日线分区 `data/bars/daily/...`，辅助数据集在其中以命名列落地：

   | 数据集 | 日线分区列 | 独立存储（日线缺少该行时） |
   | --- | --- | --- |
   | `bars:1d` | `open/high/low/close/volume/amount`、`price_status`、`turnover_rate`+`turnover_status` | — |
   | `bars:30m` | — | `data/bars/minute30` |
   | `st_status` | `is_st` + `st_status` | `data/aux/st_status/` |
   | `limit_price` | `up_limit` + `down_limit` + `limit_status` | `data/aux/limit_price/` |
   | `adj_factor` | `adjust` + `adj_status` | `data/aux/adj_factor/` |
   | `calendar` | — | `data/calendar.parquet` |
   | `security_list` | — | `data/stock_list.parquet` |
   | `security_history` | — | `data/aux/security_history/` |

2. 只提供辅助数据集的 Provider 仍可 `sync`：当日线行存在时写日线分区列；不存在时写 `data/aux/<dataset>/` 独立分区并记录缺口，读取层按 `(date, asset)` 左连接补齐。这样单数据集 Provider 不会因缺少行情而无处落盘，也不会与日线互相覆盖。
3. 写入前校验主键唯一与覆盖，重复写入幂等；失败不得留下部分写入的“已覆盖”标记。
4. 既有回测、因子、撮合与 30 分钟视图继续消费同一套标准数据；本次只补齐缺失语义列与读取分支，不重写消费逻辑。
5. 缺失语义变更后，下游读取把 `*_status != ok` 当作未知：不得再以 `up_limit <= 0`、`adjust == 1.0`、`is_st == False` 推断“无限制/无需复权/非 ST”。

### FR-5211：错误分类

1. Provider 错误必须可区分，固定九类：`no_permission`、`invalid_credential`、`rate_limited`、`network_error`、`empty_response`、`schema_mismatch`、`not_supported`、`timeout`、`budget_exceeded`。
2. 映射到 CLI：`not_supported` → 退出 `2`（声明层拦截，未进入 Provider）；`schema_mismatch` → 退出 `3`（Provider 返回的表不符合契约，属 `FAIL`）；`no_permission`/`invalid_credential`/`rate_limited`/`network_error`/`empty_response`/`budget_exceeded` → 退出 `4`（证据不足）；`timeout` 按第 3 条分小输入 `3` / 大输入 `4`。`diagnostics[].code` 一律使用上述枚举名。完整映射表见[接口契约 §5](interfaces.md#5-错误分类映射)。
3. `no_permission` 不得表现为“没有数据”，`empty_response` 不得表现为 `PASS`；`timeout`/`budget_exceeded` 判 `INCONCLUSIVE`，不判 `FAIL`，但当请求规模极小（样本集单次请求行数 ≤ 500 或黄金用例规模）仍超时时判 `FAIL`，以覆盖死循环插件。
4. 密钥类错误信息必须脱敏（只显示末 4 位或掩码）。

### FR-5212：Web 数据源配置与 CLI 共享注册表

1. “系统设置 → 数据源”页面按（数据集, 市场, 周期）展示每个键的当前启用 Provider、可选 Provider 及其风洞徽章（五态），并提供启用/替换操作；操作与 CLI `provider enable` 调用同一服务层函数，写同一份 `registry.json`。
2. 徽章非当前 `PASS` 的 Provider 不得被启用；`STALE`/`UNVERIFIED` 显示“需重检”入口。
3. 页面不提供编辑 Provider 源码的能力（写代码走 AI 工坊或外部编辑器），也不显示 token。

### FR-5213：文档

1. 新增 `docs/data-providers.md`（用户视角：六项数据、Provider 目录、CLI、注册与启用）与 `docs/data-wind-tunnel.md`（检验项、判定、诊断、样本集）；更新 `docs/SQEP.md`、`docs/initialization.md`、`docs/ai-development.md`、`docs/scope.md`、`mkdocs.yml`。
2. 文档必须区分“已实现”与“计划”，不得把未交付能力写成可用。

### FR-5214：消费侧数据集完整性、声明与路由

1. **完整性门禁**：回测/研究启动前检查所需核心数据集是否都有启用的 Provider 覆盖且本地有数据；缺失时明确拒绝运行并给出补齐入口，不得静默降级或改周期。
2. **策略数据集声明**：策略类可声明 `REQUIRED_DATASETS`（使用本规格的数据集 ID）；运行前校验缺失项并提示。本规格只提供声明与校验入口，30 分钟策略的具体声明由 `v0.5-003` 落地。
3. **市场路由**：回测/同步按证券的市场路由到对应（数据集, 市场, 周期）的启用 Provider；请求前发现该市场无启用 Provider 时立即失败并指出市场，不静默改源或跳过证券。
4. Provider 暂时不可用时报告具体缺口，不自动换源。

### FR-5215：内置 Provider 迁移与采集审计

1. Tushare/BaoStock 适配器经 `ProviderDatasetPorts` 暴露为内置 Provider，声明各自实际覆盖的数据集、市场与日期范围；不得把“接口存在”声明为“有权限”。
2. 移除下游的默认值填充：BaoStock 不声明 `limit_price` 能力（被请求返回 `NOT_SUPPORTED`），不再返回零值空表；缺失复权因子写 `adjust=NULL, adj_status=...`，不再填 `1.0`；缺失限价不再填 `0.0`；未知 ST 写 `NULL`，不再填 `False`。
3. 每条 Provider 记录可携带审计扩展列 `source`、`collected_at`、`mapping_version`；缺失时读取方不得报错。字段映射表随 Provider 源码版本化，纳入指纹。
4. 内置 Provider 的离线风洞使用 `tests/assets/` 下的录制夹具，夹具与样本集分离；不把样本集当成供应商响应。
5. `LimitPriceStore`（当日早晨限价，供 Paper 撮合与 30 分钟读取）沿用同一缺失语义：无权威限价时写 `NULL` + `limit_status`，不再以 `0.0` 表示未知；历史限价与实时限价口径不同时在 `source` 列标注，读取方按“历史优先、实时补当日”的既有顺序取值。
6. `security_list` 可选扩展列 `successor`（代码变更承继关系，如 601313 → 601360）为可选扩展；缺失时不影响 PIT 查询，读取方不得据此合并行情。

## 4. 非功能需求（Non-Functional Requirements）

- **NFR-5201（离线与确定性）**：风洞、注册、同步、样本安装与 CLI 全部可在 `--disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1,localhost` 下用样本集/夹具通过；相同 Provider 源码、声明、样本集版本与配置得到逐位一致的检验结果。
- **NFR-5202（隔离与预算）**：Provider 执行在受控子进程中，带超时（默认 60 秒；小输入 5 秒）、内存预算（默认 512 MB）与用户取消；子进程环境不含样本目录与 token 明文以外的敏感变量；联网受 `allowed_hosts` 约束。
- **NFR-5203（指纹可追溯）**：Provider 源码、声明、样本集版本与校验器版本共同构成指纹；任一变化使旧结论 `STALE`，不得继续返回 `PASS`。
- **NFR-5204（零仓库污染与体积）**：运行期产物（样本安装副本、风洞报告、同步缓存、aux 分区）只落在 `python -m scripts.artifact_paths` 或用户配置目录；样本集单文件 ≤ 500 KB；`--check-layout` 通过。
- **NFR-5205（密钥与隐私）**：token 只从环境变量或仓库外本机文件读取；不写入仓库、日志、报告、JSON、提交信息；错误信息与页面脱敏。
- **NFR-5206（质量门禁）**：全量遵守 `docs/quality.md`；CLI 与 Web 共用同一服务层函数，禁止复制业务逻辑（`R0801`）。

## 5. 推荐实施工作包

1. **WP-1 数据集契约**：`FR-5201`、`FR-5202` 的 Protocol、schema、枚举、空表工厂、市场映射；读取层缺失语义分支。
2. **WP-2 样本集**：`FR-5205` 的样本生成、manifest、`sample install` 与测试夹具接线。
3. **WP-3 风洞**：`FR-5204` 的 L1/L2/L3、判定、诊断、指纹与报告持久化。
4. **WP-4 注册与同步**：`FR-5203`、`FR-5206`、`FR-5210`、`FR-5211`、`FR-5215` 的发现、注册表、CLI、存储写入、错误分类与内置 Provider 迁移。
5. **WP-5 消费侧与界面**：`FR-5212`、`FR-5214`、`FR-5207`、`FR-5208`（`FR-5212` 是 Web 数据源配置，`FR-5214` 是消费侧完整性）。
6. **WP-6 Skill 与文档**：`FR-5209`、`FR-5213`。

## 交付状态（2026-11-24）

本文保留需求与验收合同。实现以当前源码与机器验收为准：`AC-5201`～`AC-5228` 逐项绑定测试节点；风洞 `PASS` 必须绑定当前 Provider 源码、声明与样本集指纹；非 `PASS` 不得注册。样本集只是代码正确性夹具，不代表行情分发。
