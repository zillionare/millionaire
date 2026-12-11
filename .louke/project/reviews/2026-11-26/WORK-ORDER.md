# v0.5 收尾工单（2026-11-26，维护者已裁决）

> 来源：维护者 2026-11-26 对 RELEASE-READINESS §6 的裁决 + AWS Quick 的代码 review。
> 执行人：Claude。完成后一次性跑全量（unit + ground_truth + quality + e2e + 全部门禁），再交维护者改版本号。
> 下面的 D-39～D-47 是**已定决定**，请原样写入 `2026-11-24/DECISIONS.md`（或新建 `2026-11-26/DECISIONS.md`）并在各 spec/AC 修订处注明"2026-11-26 维护者修订，见 D-xx"。
> 标 ❓ 的是本工单的解释，开工前先向维护者确认。

---

## P0 / D-39 跨周期因子的可用性规则（30m 使用日线因子）

### 问题（review 发现，需先用测试复现）

`quantide/strategies/example/_ml_intraday.py::align_daily_to_slots` 用**日线帧里出现过的日期**推"前一交易日"：

```python
sessions = sorted(set(daily_features["date"].to_list()))
previous = {day: sessions[index - 1] for index, day in enumerate(sessions) if index}
```

- 回测：`get_bars_range` 读历史库，d 日日线已存在 → 能找到 d−1 → 正确。
- 仿真/实盘：`LightGBM30mStrategy.load_daily_bars` 用 `include_forming_bar=False`，盘中 d 日日线不存在 → `previous.get(d)` 为 `None` → d 日所有槽位的 `*_d1` 为 null → `fit`/`score` 里 `fill_null(0.0)` → **训练有日线因子、打分时日线因子全为 0**，且无任何告警。
- AC-5327 的回测/仿真逐笔一致测试未暴露它，推测是因为仿真侧回放的数据里 d 日日线已存在。

### 规则（维护者决定）

对周期为 `I` 的策略使用更粗周期 `J` 的因子（当前即 30m/1M 策略使用 1d 因子），在交易日 d 的决策时点 t：

1. **默认**：只能使用 **d 的前一个交易日（按交易所日历，不按数据帧）及更早** 的 `J` bar 计算的因子值。
2. **唯一例外**：当 t 是 d 日**最后一个 30 分钟槽位**的决策点，且策略解析后的执行模式为 `cheat_on_close`（`resolve_execution(...).mode == "cheat_on_close"`）时，允许使用 **d 日的 forming bar**。决策时点 = **当日收盘时间 − n 分钟**，n 见 D-47（默认 3，即默认 14:57）。
   - **2026-11-26 维护者确认**：此时 **最后一个 30m 槽位的 forming bar 与 d 日的 1d forming bar 都可以使用**（截至决策时点的数据），与现有 1d `cheat_on_close` 语义一致。
3. forming bar 的来源**复用现有 1d `cheat_on_close` 机制**，不新造：仿真/实盘走 `LiveBarView._inject_forming`（`MarketDataHub`）；回测沿用现有 1d cheat_on_close 的回测替身。
4. **训练与推理同一规则**：同一个函数决定每一行（slot, session, 执行计划）应取哪一天的日线因子，训练面板与推理面板都调用它。历史面板中"最后槽位 + cheat_on_close"的行用 d 日日线，其余行用 d−1。
5. **回测里的例外槽位**：历史库中最后一根 30m bar 与 d 日日线都是完整收盘值，而仿真在决策时点只能看到截至该时点的 forming bar。回测必须用与 1d cheat_on_close 相同的回测替身（截至决策时点的近似值），不得直接用完整收盘 bar，否则会引入回测独有的前视偏差。❓ 若现有 1d 回测替身本身就是"用收盘值近似"，沿用并在文档中注明这一已知近似即可，不额外扩大范围。

### 实现要求

- 新增一个纯函数（建议放 `quantide/factors/` 或 `_ml_intraday.py`），输入 `slot_time`、`session`、`ExecutionPlan`、交易日历，输出"因子源日期"。`align_daily_to_slots` 改为调用它；前一交易日用 `quantide/service/bar_access.py::previous_session(calendar, d)`，**不再从数据帧推断**。
- `LightGBM30mStrategy.load_daily_bars`：显式按上述规则确定 `end`（默认 d−1；例外时 d + forming），不依赖 `include_forming_bar` 的隐含语义。
- **缺失不得静默变 0**：某槽位截面的跨周期因子全部为 null 时，视为数据缺失（`_data_missing=True`，本槽位不决策，`WARNING` 日志），不得用 `fill_null(0.0)` 打分。训练时同理，跨周期因子为 null 的行不进入训练。
- 内置 `LightGBM30mStrategy` 仍默认 `next_open`。❓ 请先确认 30m 执行路径当前是否支持 `cheat_on_close`；若不支持，本工单只要求规则函数与对齐逻辑正确并有测试，不要求为 30m 打通 cheat_on_close 成交。
- ❓ 若 30m 打通 cheat_on_close：最后槽位的标签口径（入场价/退出价）必须与成交口径一致（FR-5305"与标签同口径"）。动 `ReturnLabelSpec` 前先报维护者。

### 必须新增的测试

1. **复现**：分钟线到 d、日线只到 d−1（仿真形态） → d 日所有槽位 `*_d1` 非空且等于 d−1 的值。修复前该用例必须失败。
2. **形态无关**：同一段行情分别以"回测形态"（日线含 d）与"仿真形态"（日线到 d−1）构建面板，d 日所有槽位特征逐位相同（例外槽位除外）。
3. **例外**：`cheat_on_close` + 最后槽位 → 用 d 的 forming bar；`cheat_on_close` + 非最后槽位 → d−1；`next_open` + 最后槽位 → d−1。
4. **缺失**：d−1 日线缺失 → 槽位判数据缺失，不产生决策，不以 0 打分。
5. **一致性**：把 AC-5327 的回测/仿真逐笔一致测试扩展到"仿真侧当日日线尚不存在"的数据形态。
6. **策略风洞 S3**：扰动 d 日日线，d 日各槽位决策不变（例外槽位除外）。

### 规格修订

- v0.5-003 `spec.md` FR-5304/FR-5305/FR-5306/FR-5310、`interfaces.md` §3 对齐表、`acceptance.md` AC-5303（"forming bar 不触发决策"增加例外：仅 `cheat_on_close` 下最后槽位在"收盘前 n 分钟"决策，可读 30m 与 1d forming bar）、AC-5311（写明例外）。新增测试：`next_open` 下 forming bar 仍不触发决策；`cheat_on_close` 下仅最后槽位在收盘前 n 分钟触发一次，不在收盘时再触发第二次；n=3 时决策时点为 14:57，n=5 时为 14:55。

---

## B2 / D-40 跨周期因子按 D-39 规则开放（AC-5315 按原文实现）

- 维护者决定：P0 修复后支持跨周期因子，**对齐使用 D-39 的同一规则**。AC-5315 不改文字，按原文实现。
- 注册表 `quantide/factors/registry.py::resolve_feature_selection`：从"按周期严格过滤"改为"同周期 + 粗→细"：`30m` 可用 `30m`、`1d`；`1M` 可用 `1M`、`1d`；`1d` 引用 `30m` **仍拒绝并说明**（FR-5310 第 3 条）。
- 预设 `FactorPreset` 增加每个因子的来源周期与对齐规则（`feature_intervals` + 规则标识），并纳入指纹；改规则即 `STALE`。
- `LightGBM30mStrategy` / `LightGBM1MStrategy` 接受预设因子（`SUPPORTS_FEATURE_SELECTION = True`），去掉 `feature_columns()` 硬编码；未指定预设时默认集合与现状一致（5 个 30m 因子 + 5 个日线因子），保证现有金标准不变。
- 现有 `test_interval_filtering_rejects_cross_period_factor` 需拆分：粗→细改为允许，细→粗继续拒绝。
- **1M 使用同一规则（2026-11-26 维护者确认）**：1M 策略在月末交易日 d 决策时，默认只用 d 的前一交易日及更早的已闭合日线；唯一例外是执行模式为 `cheat_on_close` 时，在收盘前 n 分钟（D-47）可用 d 日的 1d forming bar。与 30m 共用 D-39 的同一个规则函数，不另写一套。
  - 开工时先核实 1M 现状：`LightGBM1MStrategy` 的 `aggregate_monthly(..., as_of=day)` 与 `_daily_history(day)` 在仿真形态（当日日线尚不存在）下是否与回测一致，是否存在与 P0 同类的静默缺失或填 0。按 D-39 的测试 1–6 为 1M 各补一份对应用例。
  - 注册表放开 `1M` 引用 `1d`，`LightGBM1MStrategy` 接受预设因子；默认因子集保持 `MONTHLY_FEATURE_IDS` 不变，现有金标准不变。
- 测试：`resolve_feature_selection(["ma20_slope"], "30m")` 通过；`(["m30_vwap_dev"], "1d")` 拒绝；预设改来源周期 → 指纹变化；30m/1M 策略用预设因子跑通回测与策略风洞 S1–S5。

## B1 / D-41 跨周期因子子集消融推迟到 v0.6

- AC-5325 中"可对同一策略做跨周期因子子集的消融对比"与"含跨周期因子的 SHAP 可复现"记为 v0.6；"在预设中记录来源周期"由 D-40 在 v0.5 完成。AC-5325 加注拆分。

## D-47 收盘价成交的决策时点改为"收盘前 n 分钟"参数，不硬编码 14:57

- **维护者决定（2026-11-26）**：`cheat_on_close` 的决策时点 = **当日收盘时间 − n 分钟**，n 为参数，**默认 3**（默认结果仍为 14:57）。代码中不得再出现作为决策时点的 `14:57` / `(14, 57)` 字面量。
- **收盘时间也不硬编码**：取交易日历/市场会话的收盘时间（建议复用 `execution_clock` 或日历里已有的会话定义）。这样提前收盘或未来调整会话时，决策时点自动跟随。
- **参数**：新增全局设置 `cheat_on_close_lead_minutes: int = 3`，替代现有 `cheat_on_close_time: str = "14:57"`（`quantide/data/models/app_state.py`、`quantide/config/settings.py`）。提供 `get_cheat_on_close_lead_minutes()`，以及一个由它和当日收盘时间算出决策时刻的函数，所有调用方都走这个函数。
  - **策略级覆盖（维护者确认）**：`config["cheat_on_close_lead_minutes"]` > 策略类属性 > `default_config()` > 全局设置，与 `fill_mode`/`slippage` 的解析顺序一致。解析结果放进 `ExecutionPlan`，回测、仿真、实盘、影子盘只读这一份。
  - 校验：n 为整数且 ≥ 1（n=0 即收盘时刻，已无法下单）；1d/1M 的上限沿用现有"09:00–15:00"的含义。**30m 策略要求 1 ≤ n ≤ 29**，保证决策时点落在最后一个 30m 槽位内，否则拒绝配置并说明原因。非法持久化值回退到默认 3，与现有回退行为一致。
  - **旧值不迁移（维护者确认）**：持久化状态里已有的 `cheat_on_close_time` 直接忽略，统一使用默认 n=3，不写换算或兼容代码，与 D-36"v0.6 前不考虑向后兼容"一致。删除该字段及其解析、校验函数（`parse_cheat_on_close_time` 等），Web 设置页同步改为 n。发布说明"行为变更"写明：自定义过收盘决策时间的用户需在设置里重新设定 n。
- **需要替换的硬编码（review 时 grep 所得，需逐处确认语义）**：
  - 决策时点，**必须改为参数**：`service/backtest_options.py::resolve_execution` 两个分支（`auction_close` 的 `(14, 57)` 与 `close` 分支的 `get_cheat_on_close_time()`）；`service/runner.py::_resolve_cheat_on_close_time` 及 `auction_close` 返回的 `(14, 57)`；`service/backtest_restore.py` 的 `"14:57"` 回退；`service/strategy_runtime.py`、`backtest_restore.py` 里 `close_time_fn=get_cheat_on_close_time` 的调用；`strategies/example/lightgbm_1d.py` 中以 14:57 作为决策窗口起点的逻辑。
  - 交易所规则，**不是参数**：`service/execution_clock.py::AUCTION_START` 与 `service/backtest_broker.py` 的集合竞价窗口（14:57–15:00）描述的是沪深收盘集合竞价时段。保留为具名常量，改为由"收盘时间 − 竞价时长（3 分钟）"导出，不与 n 绑定。n 改为 5 时，决策时点为 14:55，竞价窗口仍是 14:57–15:00。
  - **`auction_close` 与 `close` 合并（维护者确认）**：两者都解析为"收盘前 n 分钟"的同一个 `cheat_on_close` 计划，`FillVariant` 去掉 `auction_close` 与 `close` 的区分（`ExecutionPlan.variant` 只剩 `next_open` / `cheat_on_close`）。`fill_timing="auction_close"`/`"close"`、`cheat_on_close=True` 继续作为输入别名，解析结果相同；`runner.py` 里 `("auction_close", True, (14, 57))` 这一分支删除。`docs/execution.md` 中"两者不再合并"一段改写。
    - 合并后，n 默认 3 时 `close` 变体的行为与旧 `auction_close` 完全相同。只有自定义过 `cheat_on_close_time` 的用户受影响，已在上一条的"行为变更"中说明。
    - 集合竞价窗口仍只用于撮合规则（见上条），不再参与决策时刻的计算。
- **溯源**：回测/仿真记录（`runtime_models.cheat_on_close_time`）同时记录 n 与解析后的决策时刻；策略风洞指纹与预设纳入 n，改 n 即 `STALE`。报告页徽章（`strategy_report_views.py`）显示实际决策时刻，不写死"14:57"。
- **文档**：`docs/execution.md`、`core/order_execution.py` 文档字符串、`settings.py` 注释中把"14:57"改为"收盘前 n 分钟（默认 3，即 14:57）"。
- **测试**：
  - 默认 n=3 → 决策时点 14:57，现有全部 1d `cheat_on_close` 金标准不变。
  - n=5 → 14:55：回测、仿真、影子盘解析出同一时刻。
  - 提前收盘的会话（构造收盘时间为 11:30 的日历）→ 决策时点 11:27。
  - 30m 策略 n=30 → 配置被拒并说明原因；n=0、负数、非整数 → 拒绝；非法持久化值 → 回退 3。
  - 改 n → 策略风洞徽章 `STALE`。
  - grep 门禁：`quantide/` 下不再出现作为决策时点的 `14:57` / `(14, 57)` 字面量（竞价窗口常量的定义处除外）。

---

## B3 / D-42 30m 聚合与日线一致性：容差判定 + 明确报告

### 实测结论（样本集 v2，35 个可比交易日）

- `open`、`close`：35/35 完全一致。
- `high`/`low`：30m 聚合区间**始终落在**日线区间之内（`high_30m <= high_1d`、`low_30m >= low_1d` 全部成立），25 天不相等。这是快照合成分钟线漏掉瞬时极值的系统性差异，不是缺陷。
- `volume`/`amount`：30m 合计 / 日线 = 0.988～1.012，两者比值同步（差 < 5e-5），**单位一致**。
- 真实错误 1 处：`000040.SZ 2024-07-10` 的 30m 8 根全为 `suspended`/null，同日日线为正常成交行（2.18，620 手）。

### 判定口径（写入 v0.5-002 `spec.md` L3 第 3 条与 `interfaces.md` §3.4）

| 字段 | 规则 |
| --- | --- |
| 首根 `open` vs 日线 `open`、末根 `close` vs 日线 `close` | 相等（容差 0.5 个最小价位） |
| `high` / `low` | 包含关系：`max(high_30m) <= high_1d`、`min(low_30m) >= low_1d`；不要求相等 |
| `volume` / `amount` 求和 | 相对误差 ≤ 2% |
| 一边停牌、另一边有成交 | 记差异 |

- 整项仍为**警告级**（`Status.WARN`），不判 `FAIL`，与原 spec 一致。open/close 不一致时提示语写明"影响 30m 标签（AC-5305/5307）"。
- 报告内容：可比天数、各字段不一致天数、按首个差异排序的前 N 条（`asset/date/field/expected/got`），以及口径说明。

### 检查放在哪里（同一个服务层函数，三个入口共用）

1. **数据风洞**：Provider 同时声明 `bars:30m` 与 `bars:1d` 时，用它自己的两组输出做该检查（`L3.minute_daily_consistency`）。
2. **本地数据跨源检查**：现实情况是日线来自 Tushare、30m 来自 BaoStock，属于**跨 Provider**，单个 Provider 的风洞覆盖不到。新增一个对本地库（同一市场、同一时间窗）的检查，触发点：
   - **初始化向导**：30m 下载完成后在"数据准备"结果里展示（入口位置确定）。
   - **初始化之后新增或替换 Provider**：在 `bars:1d` 或 `bars:30m` 的 enable 动作（`provider_service` 的 enable 路径）完成后当场执行并返回报告。AI 工作台的 Provider 工坊、Web 数据源页、CLI `provider enable` 都走这条路径，因此**三处当场反馈**（AI 工作台是主路径，但 Web/CLI 不能漏）。
   - 最近一次报告持久化；30m 策略的数据就绪页或报告页显示非阻断警告徽章。
3. **样本集**：只原地修正 `000040.SZ 2024-07-10`（不违背 D-36）。**先用 BaoStock 重新取该日 30m 核实，不得手工伪造**；若 BaoStock 确实无成交 bar，保留数据并修正 `case`/`price_status` 标注，把该日列为"已知跨源差异"。重算 manifest `sha256`。其余样本**不改**。
- AC-5307 文字修订：把"30 分钟聚合与日线一致"改为"按 D-42 口径一致"。
- 测试：样本集 v2 修正后该检查无差异；构造 high 超出日线 → WARN；volume 差 5% → WARN；单位为股（×100）→ WARN 且提示单位；open 不一致 → WARN 且提示影响标签；enable 第二个 Provider 后返回报告（Web/CLI/AI 工具各一条）。

---

## B7 / D-43 AC-5323 改为金标准测试验收

- AC-5323 修订为"由 `ground_truth/datasets/test_minute_factors.py`（9 项）的函数级金标准断言覆盖"；"通过因子风洞 30m 路径"记为 v0.6。不得声称这些因子走过了因子风洞。

## B5 / D-44 AC-5218 剩余预算降级

- AC-5218 修订为"`all_shsz` 为后台任务并展示进度与北交所提示"；BaoStock 剩余预算展示记为 v0.6（BaoStock 无公开额度接口，只能本地计数）。

## B4 / D-45 52xx/53xx 机器 AC 矩阵（发布前必须完成）

- 扩展 `quantide/audit/acceptance.py`（或新增 `acceptance_v05_002.py`/`acceptance_v05_003.py`），为 AC-5201～5228、AC-5301～5327 逐项绑定测试节点；`scripts/run_v05_acceptance.py` 的 scope 覆盖 `AC-52`、`AC-53`；相应修改 `tests/quality/test_acceptance_baseline.py` 的前缀假设。
- 已撤销或推迟的 AC 在矩阵里显式标注状态与决定编号，不得静默缺席。
- RELEASE-READINESS 的覆盖数字以矩阵运行结果为准。

## B6 / D-46 `DuplicateProviderId` 保持现状

- 保留防御分支，不改代码；RELEASE-READINESS 已有说明即可。

---

## Review 附带修复（维护者已同意）

1. **发布说明补"行为变更"小节**：回测默认滑点由 0 改为 `0.001`（`main` 无此默认），升级后同参数回测收益会变化；显式传 `slippage: 0.0` 可得旧结果。
2. **风洞门禁出错即拒绝**：`quantide/factors/registry.py::_failed_wind_tunnel_ids` 的 `except Exception: return set()` 会在徽章查询出错时放行 FAIL 因子。改为出错即拒绝，并给出可读原因；加测试（徽章查询抛错 → 选择被拒绝）。不得新增 `noqa`。
3. **Provider 子进程环境**：`provider_runner.scrub_environment` 只清 `SAMPLE` 相关变量，Tushare token 等密钥仍会传给用户或 AI 写的 Provider。v0.5 至少在 `docs/data-providers.md` 写明；是否清理密钥变量另行确认。
4. **滑点后成交价未按最小价位取整**（如 8.008）：回测与仿真规则一致，不影响一致性。记入发布说明"已知限制"，v0.6 处理。
5. **RELEASE-READINESS §8** 删除"正在定位污染源"的过期段落与表格，只保留最终数字；如实注明 00:45 那次全量曾出现 1 次 `test_isolated_check_does_not_import_in_the_parent` setup ERROR，之后全量为 0。
6. e2e 偶发联网（`fetch_missing=False`）的修复已通过 review，不需要额外改造。

---

## 完成标准

- 以上各项的代码、测试、spec/AC 修订、DECISIONS 记录全部提交；不新增 `noqa`/`type: ignore`/`pragma: no cover`，不改阈值。
- 全量 `tests/unit` + `tests/ground_truth` + `tests/quality`、全量 `tests/e2e`、`check_quality`、`mypy quantide`、`--check-layout`、`git diff --check` 全绿；`run_v05_acceptance.py` 覆盖 50xx/52xx/53xx 且无"缺失"。
- 更新 RELEASE-READINESS 与 RELEASE-NOTES-DRAFT 的 AC 总表、已知限制、行为变更。
- 不改版本号，不 push、merge、打 tag 或部署；交维护者。
