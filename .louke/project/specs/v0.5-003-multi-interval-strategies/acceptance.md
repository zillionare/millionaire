# 多周期机器学习策略与 AI 策略工坊 — 验收标准（Acceptance Criteria）

- 状态：实施验收标准；实际执行结果见[夜间进度](../../reviews/2026-11-24/PROGRESS.md)及对应提交的 CI。
- 规范来源：[主规格](spec.md)、[接口契约](interfaces.md)、[测试计划](test-plan.md)。

## 1. 验收总表

| AC 编号 | 对应需求 | 验收判定标准 |
| --- | --- | --- |
| AC-5301 | FR-5301 | 三个类名、`STRATEGY_ID`、文件名与 `BAR_INTERVAL` 一致（`STRATEGY_ID` 取类名，2026-11-25 维护者修订，见 D-23）；仓库当前源码、测试、当前文档与 Skill 中不再出现 `MLMomentumReversalStrategy`/`LightGBM30mSmokeStrategy`（`.louke` 历史记录除外）；历史材料首行有更名指针。 |
| AC-5302 | FR-5301 | 旧名在 `quantide/` 与 `skills/` 中零命中；改名后 `millionaire strategy list --json` 返回 `LightGBM1DStrategy`/`LightGBM30mStrategy`/`LightGBM1MStrategy` 三项，且每项的 `bar_interval` 为 `1d`/`30m`/`1M`（`STRATEGY_ID` 取类名，2026-11-25 维护者修订，见 D-23；模板名与文件名仍为 snake_case）。 |
| AC-5303 | FR-5303 | 30 分钟策略在每个交易日 8 个闭合槽位各决策一次；forming bar（未闭合）绝不触发决策；用带 forming bar 的行情喂入时，决策次数仍为 8。**2026-11-26 维护者修订，见 D-39**：唯一例外是 `cheat_on_close` 下最后一个槽位在“收盘前 n 分钟”（默认 3，即 14:57）决策，可读 30m 与 1d 的 forming bar；`next_open` 下 forming bar 仍不触发决策。 |
| AC-5304 | FR-5303 | 同一槽位对池内候选打分并选 top-k；`top_k=2`、5 只候选时恰好买入 2 只，排名依据可复现。 |
| AC-5305 | FR-5304 | 标签为“次日首根 30m bar 开盘 / 信号次根 bar 开盘 − 1”；用 3 只股票 × 3 天的 30m 手算样本逐位核对；15:00 槽位的入场落在下一交易日首根。**2026-11-26 维护者修订，见 D-39**：跨周期因子在训练与推理用同一规则（默认 d−1；`cheat_on_close` 最后槽位可用 d 的 forming bar）。 |
| AC-5306 | FR-5304 | 退出日无 30m bar 时标签为 `null`，不顺延到下一存在 bar。日内往返标签由**标签 oracle 测试**直接对拍（不是靠风洞推断）：用同一输入分别计算正确标签与日内往返标签，断言二者在含隔夜跳空的样本上不相等，且训练集只接受前者。 |
| AC-5307 | FR-5304 | 30m 首根 bar 开盘价与当日日线 `open` 一致；数据风洞 L3 的“30 分钟聚合与日线一致”在样本上通过。**2026-11-26 维护者修订，见 D-42**：改为“按 D-42 口径一致”——首根 open / 末根 close 对日线相等（容差 0.5 最小价位），high/low 只要求包含关系，volume/amount 求和相对误差 ≤ 2%，一边停牌另一边有成交记差异；整项为 `WARN`。 |
| AC-5308 | FR-5305 | 卖出意图在次日首根 bar 开盘成交，且用**成交时点**的 `avail` 判定；构造“上一日收盘发单、次日开盘 avail 充足”的手算账本，卖出成功且不被判违规。 |
| AC-5309 | FR-5305 | 成交时点 `avail` 不足仍发出卖出的策略被 S4 判 `FAIL`；不依赖 Broker 拒单兜底。 |
| AC-5310 | FR-5305 | 涨停买入、跌停卖出（含跌停开盘）记为未成交意图并在下一根 bar 重新决策；限价缺失时不推算、不成交。 |
| AC-5311 | FR-5306 | 前一交易日日线因子从 d+1 日首根 30m bar 起才参与决策；把 d 日因子用于 d 日盘中决策的实现被 S3 截断扰动判 `FAIL`。**2026-11-26 维护者修订，见 D-39**：唯一例外是 `cheat_on_close` 下最后一个槽位在收盘前 n 分钟决策，可读 d 的 forming bar；`next_open` 下 forming bar 仍不触发决策；跨周期因子整截面全 null 视为数据缺失，不以 0 打分。 |
| AC-5312 | FR-5307 | 滚动训练只使用退出时点早于决策时点的样本；构造“标签持有期跨过决策时点”的样本，断言其不进入训练集。 |
| AC-5313 | FR-5308 | `LightGBM1DStrategy` 补齐 `REQUIRED_DATASETS` 声明与缺失语义读取；声明缺失数据集时运行前拒绝并给出补齐入口。 |
| AC-5314 | FR-5309 | 月线策略在已闭合月份最后交易日收盘决策、下月首个交易日开盘执行；`cs_rank` 标签区间与执行口径一致；残月不参与。 |
| AC-5315 | FR-5310 | 因子注册表允许 `30m` 策略引用 `1d` 因子（`previous_day_close`）与 `1M` 策略引用 `1d` 因子（`month_end_close`），拒绝 `1d` 策略引用 `30m` 因子并说明；所选因子与采样规则写入预设与指纹。**2026-11-26 维护者修订，见 D-40**：按原文实现；预设记录每个因子的来源周期（`feature_intervals`）并纳入指纹。 |
| AC-5316 | FR-5311 | 合法策略 S1–S5 全部 `PASS`，报告含五态徽章与首个差异；零成交冒烟判 `INCONCLUSIVE`；预算不足判 `INCONCLUSIVE`。 |
| AC-5317 | FR-5311 | 改造截断点之后的数据，截断点之前的信号与订单逐位不变（S3）；两次相同输入的运行结果一致（S5）；篡改策略源码后徽章由 `PASS` 变 `STALE`。 |
| AC-5318 | FR-5311 | **仿真门禁**：非当前 `PASS` 的策略（`FAIL`/`INCONCLUSIVE`/`STALE`/`UNVERIFIED`）无法转入仿真；回测仍可运行但报告页显著标注徽章。 |
| AC-5319 | FR-5312 | 工作台以 `artifact_kind=strategy` 复用会话内核：写策略、跑风洞、跑回测三工具可用，修复上限 3 轮；工具集不含任意 Shell；会话不可中途切换 `artifact_kind`。 |
| AC-5320 | FR-5313 | `strategy init/check/list` 与 `backtest run` 在 `--json` 下输出合法标准 JSON（无 `NaN`/`Infinity`），退出码符合 `0/2/3/4`；`skills/millionaire-strategy-authoring/SKILL.md` 存在且含 A 股陷阱清单；`millionaire-factor-mining` Skill 已更新策略名；`mkdocs build --strict` 零警告。 |
| AC-5322 | FR-5302 | 默认标的池等于 `v0.5-002` 的 `EXAMPLE_POOL_30M`（30 只），默认区间为最近 1 年；池规模 20–50 之外的参数被拒绝；默认池单槽位 p95 耗时 ≤ 5 秒、整日 ≤ 40 秒，超预算记录 `timing_budget_exceeded`。实测（2026-11-24，离线样本）：p95 51.6 ms、整日约 381 ms，见 `test_strategy_timing_budget.py`。 |
| AC-5323 | FR-5306 | 五个 30 分钟内置因子（`m30_open_return`/`m30_vwap_dev`/`m30_volume_ratio`/`m30_realized_vol`/`m30_limit_distance`）各带 ID、公式与预热期，全部通过因子风洞 `30m` 路径；按 `asset` 分组、无未来 bar；`up_limit` 缺失时 `m30_limit_distance` 为 `null`。**2026-11-26 维护者修订，见 D-43**：改为“由 `ground_truth/datasets/test_minute_factors.py`（9 项）的函数级金标准断言覆盖”；“通过因子风洞 30m 路径”记为 v0.6，不得声称这些因子走过了因子风洞。 |
| AC-5324 | FR-5307 | 三策略声明各自 `REQUIRED_DATASETS`（30m 额外含 `bars:30m`）；默认重训频率与窗口生效（30m 每 5 交易日 / 480 根 bar，日线每 20 交易日 / 750 日，月线每 12 月 / 60 月）；LightGBM 以确定性参数运行。 |
| AC-5325 | FR-5309 / FR-5310 | 30 分钟策略使用前一交易日日线因子、月线策略使用月末采样日线因子，二者都在预设中记录来源周期，并可对同一策略做跨周期因子子集的消融对比；SHAP 解释在含跨周期因子的模型上可复现。**2026-11-26 维护者修订，见 D-41**：跨周期因子子集消融对比与含跨周期因子的 SHAP 可复现记为 v0.6；“在预设中记录来源周期”由 D-40 在 v0.5 完成。 |
| AC-5326 | story §3.2.6 / §3.2.8 | 三个内置策略在默认配置下策略风洞 `PASS`，并各有一份 Shadow-Run 对照证据；30 分钟 Shadow-Run 在进程强杀重启后从最近已闭合 bar 恢复，不重发委托、不漏算窗口。 |
| AC-5327 | FR-5305 | 30 分钟策略的 PIT 排雷、涨跌停不可成交、停牌不可成交、手续费/印花税/滑点在回测与仿真中按同一规则建模；同一区间回测与仿真的成交价与费用逐笔一致。 |
| AC-5321 | NFR-5301～5305 | 全量离线测试通过；`python -m scripts.check_quality`、`python -m mypy quantide`、`--check-layout` 与 `git diff --check` 通过；无新增 `noqa`/`type: ignore`/`pragma: no cover`，未改阈值。**测试覆盖口径说明（D-51，2026-12-03）**：本条绑定的 release-surface 测试片段已收窄为本地死链/破图结构性检查；过期状态短语等语义性检测不再通过字符串比对断言，由人工/LLM review 把关。 |

## 2. 阻断判定原则

- 任一 `AC-5301`～`AC-5327` 出现空测试、skip、xfail、用生产被测函数自证 oracle、或修改既有门禁阈值，视为未通过。
- 标签与执行的手算对拍采用逐位精确相等，不适用浮点金额容差豁免。这里的“逐位”指标签与信号的**输入按相同顺序、相同浮点运算得到相同结果**：oracle 用与生产相同的运算顺序计算收益，避免 IEEE-754 结合律差异；含税费的账本用 `Decimal` 或整数分记账，避免累计误差。
- S3 的截断点前一致性要求逐位相等（含 `null` 掩码与 dtype）。

## 3. 与既有门禁的关系

- 策略风洞的仿真门禁（必须当前 `PASS`）比 `v0.5-001` 的因子门禁（只阻断 `FAIL`）更严格，这是有意设计，不视为不一致。
- 本规格不放宽任何既有门禁；改名不改变任何阈值、种子或容差。
