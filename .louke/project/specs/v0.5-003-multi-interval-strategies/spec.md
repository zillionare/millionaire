# 多周期机器学习策略与 AI 策略工坊 — 主规格（Spec）

- **Spec ID**：`v0.5-003-multi-interval-strategies`
- **状态**：`Draft for implementation`。本文把[用户故事](story.md)（2026-11-23 定稿）转成可执行合同；进度见[夜间进度](../../reviews/2026-11-24/PROGRESS.md)，自行拍板的决定见[DECISIONS](../../reviews/2026-11-24/DECISIONS.md)。
- **创建日期**：2026-11-24
- **关联文档**：[用户故事](story.md)、[接口契约](interfaces.md)、[验收标准](acceptance.md)、[测试计划](test-plan.md)。
- **上游依赖**：`v0.5-002` 的 `bars:30m` 可选数据集、`REQUIRED_DATASETS` 声明与市场路由、工作台 `artifact_kind` 内核、`EXAMPLE_POOL_30M` 常量；`v0.5-001` 的因子风洞、预设/消融、SHAP 与 Shadow-Run；`v0.4-001` 的 `audit/future.py`、`mutations.py`、`cutoffs.py`、`audit/account.py`。

## 1. 目标与强约束边界

1. **三个周期都是实战级**：`LightGBM1DStrategy`、`LightGBM30mStrategy`、`LightGBM1MStrategy` 共用同一份决策代码，回测/Shadow-Run/仿真之间没有“仅回测”的捷径分支。
2. **T+1 贯穿标签与执行**：训练标签只用 T+1 下真实可实现的收益；卖出只针对成交时点的可卖数量；不依赖 Broker 拒单纠错。
3. **只用已闭合 bar**：决策与特征一律 `include_forming_bar=False`。
4. **跨周期无未来**：日线因子在 d 日收盘后才可用，从 d+1 日首根 30 分钟 bar 起参与决策；月末采样只使用已闭合月份。
5. **训练不泄漏**：滚动训练只用标签退出时点早于当前决策时点的样本（purge），必要时加 embargo。
6. **门禁一致且更严**：任何策略进入仿真都必须当前指纹 `PASS`；回测可在非 `PASS` 下运行，但报告页显著标注徽章。
7. **不重写既有回测/因子/撮合**：只扩展周期、标签、截面选择与风洞接线。
8. **质量门禁不退坡**：遵守 `docs/quality.md`；不新增 `noqa`/`type: ignore`/`pragma: no cover`，不改阈值。

## 2. 编号约定

- 功能需求 `FR-5301`～`FR-5313`，非功能需求 `NFR-5301`～`NFR-5305`，验收标准 `AC-5301`～`AC-5327`。
- 引用上游需求带规格前缀，如 `v0.5-002 FR-5202`。

## 3. 功能需求（Functional Requirements）

### FR-5301：三周期策略命名与目录

1. 内置策略按周期命名，类名后缀与 `BAR_INTERVAL` 一致：

   | 周期 | 类名 | `STRATEGY_ID` | `BAR_INTERVAL` |
   | --- | --- | --- | --- |
   | `1d` | `LightGBM1DStrategy` | `LightGBM1DStrategy` | `1d` |
   | `30m` | `LightGBM30mStrategy` | `LightGBM30mStrategy` | `30m` |
   | `1M` | `LightGBM1MStrategy` | `LightGBM1MStrategy` | `1M` |

   `STRATEGY_ID` 取类名（2026-11-25 维护者修订，见 D-23）；文件名与模板名仍是 snake_case，二者是不同层命名。

2. 文件按周期命名：`lightgbm_1d.py`、`lightgbm_30m.py`、`lightgbm_1m.py`；共享训练/决策支持留在 `_ml_support.py`。
3. v0.6 前不保留别名：类名、`STRATEGY_ID`、文件名、预设中的 `strategy_id`、ModelStore 键、CLI 参数、`SKILL.md`、当前文档与测试直接改名。
4. **历史材料不改名**：`.louke/project/reviews/` 下已归档的审查记录与 `v0.5-001`、`v0.2-001` 等已定稿规格保留旧名，作为历史证据；只在文首加一行“策略已更名”的指针。
5. 原 `LightGBM30mSmokeStrategy` 的均线择时逻辑不再作为内置策略，改写为 AI 策略工坊的 `rule_30m` 模板（`FR-5311`）。

### FR-5302：30 分钟默认标的池与耗时预算

1. 默认标的池直接引用 `v0.5-002` 固定的 `quantide.data.datasets.example_pool.EXAMPLE_POOL_30M`（30 只沪深标的），默认回测区间为最近 1 年；用户可在参数中改池与区间。
2. 池规模上限 50、下限 20；超出范围时参数校验拒绝，不静默截断。
3. **时效预算**：在默认池（30 只）与默认窗口下，单次槽位的特征计算 + 推理必须在下一根 bar 开盘前完成。验收口径为：单槽位 p95 耗时 ≤ 5 秒（本地参考机，单线程），整日 8 槽位合计 ≤ 40 秒；超预算时记录 `timing_budget_exceeded` 诊断，不静默继续。
   - 实测（2026-11-24，离线样本、默认池、单线程）：48 个已预热槽位 p50 48.3 ms、**p95 51.6 ms**、max 54.0 ms，整日 8 槽位约 381 ms，均在预算内；测量由 `tests/unit/quantide/service/test_strategy_timing_budget.py` 固定。
4. 该标的池即 `v0.5-002` 向导 `example_pool` 档位的下载范围。

### FR-5303：`LightGBM30mStrategy` 决策形式

1. 每个交易日 8 个闭合槽位（10:00、10:30、11:00、11:30、13:30、14:00、14:30、15:00）各决策一次；forming bar 永不触发。
2. **池内截面排序**：每个槽位对标的池内候选打分并排序，选 top-k；未持有且满足条件时买入。同一槽位的截面标签持有期一致，排名可比。
3. 决策所需数据不足（缺 30m bar、缺前一交易日日线因子、标的停牌）时跳过该标的并记录原因，不静默填充。
4. 不依赖日线模型先选池：30 分钟策略是完整策略，不读取任何“日线模型输出”。

### FR-5304：30 分钟标签（T+1 可实现）

1. **入场**：信号 bar 的下一根 bar 开盘价；15:00 槽位的信号在下一交易日首根 bar 开盘入场。
2. **退出**：最早可卖的 bar，即**入场日的下一交易日首根 30 分钟 bar**，**以开盘价卖出**（含集合竞价形成的开盘价）。
3. **标签** = 退出价 / 入场价 − 1。
4. 禁止以当日内往返收益作为标签；标签定义（入场/退出规则、持有期）写入预设与指纹。
5. 退出价取自首根 30 分钟 bar 的开盘价，须与当日日线 `open` 一致；该一致性由 `v0.5-002` 数据风洞 L3 的“30 分钟聚合与日线一致”检查保障。
6. 退出日无该标的 30m bar 时标签为 `null`，不顺延到下一存在 bar。

### FR-5305：30 分钟执行（与标签同口径）

1. **卖出时点**：持仓在最早可卖时点，即次日首根 bar 开盘，按前一已闭合 bar（上一交易日 15:00）的排名决定去留：不在 top-k 则以开盘价卖出，否则继续持有，并在后续槽位重新评估。
2. **可卖数量在成交时点判定**：上一交易日 15:00 发出、次日开盘成交的卖出意图，用成交时点的 `avail` 判定，因此合法；在成交时点 `avail` 不足的卖出即违规（`FAIL`）。
3. **成交口径**沿用 `next_open`；同一标的不重复挂单。
4. **盘中槽位的卖出**只在**当日**允许：同一交易日内，持仓在某槽位跌出 top-k 时以 `next_open` 在该槽位的下一根 bar 开盘卖出；卖出的数量同样用成交时点的 `avail` 判定，T+1 未解锁时 `avail=0`，因此当日买入的仓位当日不可卖，卖单不发出（不是发单后被拒）。
5. 上一交易日 15:00 的排名只用于次日首根 bar 的开盘去留；之后的槽位按当日每个闭合 bar 的排名独立重评。
6. 涨停买入、跌停卖出（含跌停开盘）按 `limit_price` 视为不可成交，记录为未成交意图，下一根 bar 重新决策，不静默跳过；限价缺失时按 `v0.5-002` 缺失语义处理，不推算。
7. **收盘价成交的决策时点（2026-11-26 维护者修订，见 D-47）**：`cheat_on_close` 的决策时点 = 当日收盘时间 − n 分钟，n 为参数默认 3（默认 14:57）；收盘时间取会话定义。`auction_close` 与 `close` 合并为同一个 `cheat_on_close` 计划。30m 策略要求 1 ≤ n ≤ 29，保证决策时点落在最后一个 30m 槽位内。

### FR-5306：30 分钟特征与跨周期对齐

1. **30 分钟内置因子**（均需通过因子风洞 `30m` 路径；ID 与公式见[接口契约 §10](interfaces.md#10-30-分钟内置因子契约)）：

   | 因子 ID | 公式（示意） |
   | --- | --- |
   | `m30_open_return` | `close / 当日首根 open − 1` |
   | `m30_vwap_dev` | `close / 当日累计 VWAP − 1`，VWAP = Σamount / Σvolume |
   | `m30_volume_ratio` | `本根 volume / 近 N 根（不含本根）volume 均值`，默认 N=8 |
   | `m30_realized_vol` | 当日已闭合 bar 对数收益的标准差 |
   | `m30_limit_distance` | `(up_limit − close) / close`；`up_limit` 缺失时为 `null` |
2. **日线因子（跨周期）**：前一交易日收盘后的日线因子值，按 as-of 规则对齐到当日所有 30 分钟 bar。对齐规则固定为“d 日收盘值从 d+1 日首根 bar 起可用”，写入预设与指纹。（2026-11-26 维护者修订，见 D-39：源日期按交易所日历取 d 的前一交易日，不再从数据帧推断；唯一例外是 `cheat_on_close` 下最后一个槽位在收盘前 n 分钟决策，可用 d 的 forming bar。跨周期因子整截面全 null 视为数据缺失，不以 0 打分。）
3. 更多 30 分钟因子由用户在 AI 因子工坊生成（声明 `bar_interval="30m"`）。

### FR-5307：运行契约（所需数据集、重训频率与窗口）与防泄漏

1. **所需数据集**：`LightGBM1DStrategy` 声明 `("bars:1d", "security_list", "st_status", "limit_price", "adj_factor")`；`LightGBM30mStrategy` 在其上增加 `"bars:30m"`；`LightGBM1MStrategy` 声明与日线相同（月末采样仍用日线数据）。缺失时按 `v0.5-002 FR-5214` 在运行前拒绝。
2. **默认重训频率与窗口**：30m 每 5 个交易日重训一次，训练窗口 480 根 30m bar（约 12 个交易日 × 8 槽位 × 5 只样本标的的等价规模）；日线每 20 个交易日重训，窗口 750 个交易日；月线每 12 个月重训，窗口 60 个月。全部可在预设中覆盖。
3. 训练窗口以 bar 计；每次重训只使用**标签退出时点早于当前决策时点**的样本（purge）。
4. 当标签持有期跨越训练窗口边界时，按需加 embargo（默认 1 根 bar），确保训练样本的退出时点不晚于决策时点。
5. 滚动重训使用固定种子；LightGBM 强制 `deterministic=True`、`num_threads=1`、`force_row_wise=True`，保证同一输入逐位可复现。模型引用不可变，带特征清单、训练区间与标签定义。
6. 研究与消融回放不改变正在运行的 Paper 账户加载的正式模型（沿用 `v0.5-001`）。

### FR-5308：`LightGBM1DStrategy` 实战级补齐

1. 现有日线 ML 策略更名并逐项补齐 `story §3.2`：
   - 同一代码路径（回测/Shadow-Run/仿真）；
   - PIT 排雷按决策时点（沿用 `v0.5-001 FR-5009`）；
   - 缺失数据不降级（`v0.5-002` 缺失语义）；
   - 固定种子、不可变模型引用；
   - 预设驱动（因子子集、标签、训练窗口、top-k）。
2. 现实现中属于演示简化的部分逐项列出并在本文 §5 记录处置。

### FR-5309：`LightGBM1MStrategy`

1. `BAR_INTERVAL = "1M"`；在已闭合月份的最后一个交易日收盘后决策，下月首个交易日开盘执行（沿用 `MonthlyMAStrategy` 的意图存储与 `next_open` 执行）。
2. **特征**：月末收盘采样的日线因子与 `1M` 因子插件可混用，二者都记录来源周期；残月不参与。
3. **标签**：下月截面收益排名（`cs_rank`），区间与执行口径一致（下月首日开盘到再下月首日开盘）。
4. **股票池**：PIT 排雷规则按决策时点判定。

### FR-5310：跨周期因子注册与对齐

1. 因子注册表从“按周期严格过滤”扩展为“同周期 + 显式声明的跨周期采样”：

   | 策略周期 | 可用因子周期 | 对齐规则 |
   | --- | --- | --- |
   | `1d` | `1d` | 现状 |
   | `30m` | `30m`、`1d` | 日线因子：d 日收盘值从 d+1 日首根 bar 起可用 |
   | `1M` | `1M`、`1d` | 日线因子：取已闭合月份最后一个交易日收盘值 |

   （2026-11-26 维护者修订，见 D-40：按原文实现，注册表从“按周期严格过滤”改为“同周期 + 粗→细”；`FactorPreset` 记录每个因子的来源周期 `feature_intervals` 并纳入指纹。）

2. 所选因子、来源周期与对齐规则写入预设并纳入指纹。
3. 细周期因子用于粗周期策略（如 `30m` 因子用于日线策略）**不支持**，注册时拒绝并说明。
4. 跨周期对齐的正确性由策略风洞 S3 的未来截断扰动在策略层面验证。（2026-11-26 维护者修订，见 D-39/R-10：S3 的扰动按同一规则处理——默认当日日线不可见；只有 `cheat_on_close` 下最后槽位在决策时点可见当日 forming bar。）

### FR-5311：策略风洞 S1–S5

| 检查 | 内容 | 复用 |
| --- | --- | --- |
| **S1 契约与静态检查** | 声明完整（`STRATEGY_ID`/`VERSION`/`DISPLAY_NAME`/`BAR_INTERVAL`/`PARAMS`/`REQUIRED_DATASETS`）；无网络、无系统时间、无越权文件读写、无直接存储访问；只用 `include_forming_bar=False` | 因子风洞静态检查 |
| **S2 冒烟回测** | 在样本区间上无异常跑完；**零成交判 `INCONCLUSIVE`** | 回测引擎 |
| **S3 未来截断扰动** | 改动截断点之后的数据，截断点之前的信号与订单不变 | `v0.4-001 audit/future.py`、`mutations.py`、`cutoffs.py` |
| **S4 账户守恒与交易规则** | 现金与持仓守恒；**成交时点超出可卖数量的卖单即 `FAIL`**（不允许依赖 Broker 拒单）；涨跌停、停牌不可成交意图如实记录 | `v0.4-001 audit/account.py` |
| **S5 确定性** | 相同数据、参数、种子两次运行结果一致 | — |

1. 结论五态：`PASS`/`FAIL`/`INCONCLUSIVE`/`STALE`/`UNVERIFIED`；指纹绑定源码、参数、数据与检查版本，改动即 `STALE`。
2. **仿真硬门禁**：任何策略（内置、手写或 AI 生成）进入仿真都必须是当前指纹 `PASS`。回测可在非 `PASS` 状态运行，但报告页显著标注徽章。
3. 该门禁比 `v0.5-001` 对普通因子的门禁（只阻断 `FAIL`）更严格，两者有意不同。
4. 策略风洞与数据风洞共用隔离子进程、超时/内存预算与取消；预算不足判 `INCONCLUSIVE`。

### FR-5312：AI 策略工坊与模板

1. 工作台复用 `v0.5-002` 抽出的会话内核，`artifact_kind = strategy`；工具集为写入策略插件、运行策略风洞、运行回测；修复上限 3 轮，不得修改检查阈值。
2. 模板：`LightGBM1DStrategy`、`LightGBM30mStrategy`、`LightGBM1MStrategy`、`MonthlyMAStrategy`（已有）、`rule_30m`（由原 30 分钟均线择时改写）、`rule_rotation`（规则型多标的轮动，新增）。
3. `rule_30m` 与 `rule_rotation` 都是普通 `BaseStrategy` 子类，走同一 S1–S5，不享受任何豁免。

### FR-5313：策略 CLI、Skill 与文档

1. CLI（与 Web 同源）：

   ```bash
   millionaire strategy init my_breakout --template rule_30m --json
   millionaire strategy check my_breakout --json      # S1–S5
   millionaire strategy list [--json]
   millionaire backtest run --strategy my_breakout --start 2024-01-01 --end 2024-12-31 --json
   ```

   退出码沿用 `0/2/3/4`。

2. 新增 `skills/millionaire-strategy-authoring/SKILL.md`，纪律与因子 Skill 一致，并单列 A 股陷阱清单：T+1 可卖数量（按成交时点判定）、`next_open` 下的重复挂单、forming bar、涨跌停与跌停开盘不可成交、跨周期对齐、标签泄漏。
3. 同步更新 `skills/millionaire-factor-mining/SKILL.md` 中的策略名。
4. 文档：新增 `docs/multi-interval-strategies.md` 与 `docs/strategy-wind-tunnel.md`；更新 `docs/strategies.md`、`docs/factors-and-ml.md`、`docs/execution.md`、`docs/paper-trading.md`、`docs/design/ml_momentum_reversal.md`、`docs/design/ml_30m_smoke.md`、`mkdocs.yml`。

## 4. 非功能需求

- **NFR-5301（离线与确定性）**：策略风洞、CLI、模板与文档构建全部可离线运行；相同数据、参数、种子得到逐位一致的结果。
- **NFR-5302（隔离与预算）**：策略风洞在受控子进程执行，带超时、内存预算与取消；超预算判 `INCONCLUSIVE`。
- **NFR-5303（指纹可追溯）**：策略源码、参数、所需数据集、数据指纹与检查版本共同构成指纹；任一变化使旧结论 `STALE`。
- **NFR-5304（零仓库污染）**：运行期产物只落在 artifact 目录或用户配置目录；`--check-layout` 通过。
- **NFR-5305（质量门禁）**：全量遵守 `docs/quality.md`；CLI 与 Web 共用同一服务层函数。

## 5. `LightGBM1DStrategy` 演示简化项处置

| 现实现简化 | 处置 |
| --- | --- |
| 训练标签只支持 `raw_return` 之外的两种截面标签 | 已有 `excess_mean`/`cs_rank`（`v0.5-001 FR-5010`），保留并纳入预设 |
| 缺少统一 `REQUIRED_DATASETS` 声明 | 补齐，声明 `bars:1d`、`security_list`、`st_status`、`limit_price`、`adj_factor` |
| 缺失值按默认值处理 | 改为 `v0.5-002` 缺失语义，`*_status != ok` 视为未知 |
| 无策略风洞 | 接入 S1–S5，仿真前必须 `PASS` |
| 填充时序配置分散 | 统一由 `backtest_options.resolve_fill_mode` 解析（`v0.5-001` P0 修复已落地） |

## 6. 推荐实施工作包

1. **WP-1 重命名**：`FR-5301` 的类名、`STRATEGY_ID`、文件名、引用与文档；历史材料只加指针。
2. **WP-2 30 分钟策略**：`FR-5303`～`FR-5307` 的决策、标签、执行、特征、滚动训练。
3. **WP-3 月线与日线补齐**：`FR-5308`、`FR-5309`。
4. **WP-4 跨周期因子**：`FR-5310`。
5. **WP-5 策略风洞**：`FR-5311` 的 S1–S5、判定、指纹与仿真门禁。
6. **WP-6 工坊、CLI、Skill 与文档**：`FR-5312`、`FR-5313`。

## 交付状态（2026-11-24）

本文保留需求与验收合同。实现以当前源码与机器验收为准：`AC-5301`～`AC-5327` 逐项绑定测试节点；内置三策略必须以策略风洞 `PASS` 与 Shadow-Run 证据验收；仿真入口只接受当前指纹 `PASS`。
