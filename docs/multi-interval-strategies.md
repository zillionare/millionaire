# 多周期机器学习策略

Millionaire 内置三个周期的 LightGBM 策略，并共用确定性 LightGBM 训练、策略风洞与 Shadow-Run 对照框架（其中组合选因子支持日线与 30 分钟，1M 预设驱动延至 v0.6；单笔 SHAP 预测解释与预设消融当前在日线 `LightGBM1DStrategy` 提供，30m/1M 规划至 v0.6）。三个策略都是完整实现的周期示例。

## 三个内置策略

| 周期 | 类 | `BAR_INTERVAL` | 决策时点 | 执行时点 |
| --- | --- | --- | --- | --- |
| 日线 | `LightGBM1DStrategy` | `1d` | 收盘前 n 分钟（需实时行情）或每日收盘 | 收盘模式即时提交，next_open 次日开盘 |
| 30 分钟 | `LightGBM30mStrategy` | `30m` | 每根闭合 30m bar | 下一根 bar 开盘 |
| 月线 | `LightGBM1MStrategy` | `1M` | 已闭合月份最后交易日收盘 | 下月首个交易日开盘 |

三者共用同一份决策代码路径：回测、Shadow-Run 与仿真之间没有“仅回测”的捷径分支。

## 30 分钟策略：T+1 是可实现性的核心

30 分钟机器学习最容易被写错的地方是 T+1。内置策略按以下口径实现，可作为自写分钟策略的参照基线：

- **决策**：每个交易日 8 个闭合槽位（10:00、10:30、11:00、11:30、13:30、14:00、14:30、15:00）各决策一次；forming bar 永不触发。30 分钟策略默认按 `next_open` 执行。内置 `LightGBM30mStrategy` 的受信入口可在收盘窗口使用 `cheat_on_close`，其他 30 分钟策略仍按 `next_open`。
- **池内截面排序**：每个槽位对标的池内候选打分并排序，选 top-k。
- **标签**：入场为信号 bar 的下一根 bar 开盘（15:00 槽位顺延到下一交易日首根）；退出为**入场日的下一交易日首根 30 分钟 bar 开盘**；标签 = 退出价 / 入场价 − 1。禁止用当日内往返收益作标签。
- **卖出**：每个闭合槽位在决策时按当前持仓 `avail` 检查可卖数量：当日买入的仓位全天 `avail == 0`，因此当日任何槽位（含 15:00）都不会发出卖单（而不是发单后被 Broker 拒），等到下一交易日开盘后随 `avail` 解锁重新评估去留；此前已解锁的持仓（`avail > 0`）若在 15:00 离开 `top_k`，则在 15:00 排队并于下一交易日首根 bar 开盘成交退出。
- **涨停买入、跌停卖出**（含跌停开盘）按 `limit_price` 视为不可成交，记录为未成交意图并在下一根 bar 重新决策；限价缺失时不推算。

默认标的池是固定的 30 只沪深标的（与初始化向导“示例标的” `example_pool` 档位同一份名单；向导该档位先下载最近 1 年的示例池，成功后还会自动在后台继续补齐全部沪深标的最近 1 年分钟线，回测区间仍需落在对应的本地分钟行情范围内），池规模限制在 20–50 只。

### 跨周期因子

30 分钟策略在全部 8 个闭合槽位（含 15:00 槽位）均使用**前一已收盘交易日的日线因子**（`alignment_rule = "d-1_calendar"`）：d 日收盘后的日线因子从 d+1 日全部 30 分钟槽位参与决策（训练前直接剔除跨周期列为 null/NaN 的行而不补 0；若某个决策槽位全部跨周期列缺失则跳过当槽位）。`LightGBM30mStrategy`（`SUPPORTS_FEATURE_SELECTION = True`）支持通过预设或配置选用任意 1d 内置/插件因子及 30m 内置/插件因子（1M 预设驱动延至 v0.6）；对齐规则（`alignment_rule`）与来源周期（`feature_intervals`）写入 `FactorPreset` 和风洞指纹，门禁因子集与策略实际选用的特征一致，改动即 `STALE`。月线 `LightGBM1MStrategy` 当前继续使用内置月度特征与月末采样日线特征。

细周期因子用于粗周期策略（例如把 30 分钟因子用于日线策略）**不支持**，注册时会明确拒绝。

## 训练不泄漏

滚动训练只使用**标签退出时点不晚于当前决策时点**的样本（purge），再按配置的隔离带 `embargo_bars`（默认 1）把训练边界向前推：取面板中不晚于决策时点的去重决策槽位升序排列，退出时点上限取 `ordered_slots[-(1+embargo_bars)]`（`embargo_bars=0` 时即决策时点本身），退出落在最近 `embargo_bars` 个已闭合槽位内的样本在切窗口前被剔除，避免标签边界与决策 bar 重叠。该隔离带随模型 provenance 记录。拟合前再剔除跨周期特征为 null/NaN/非有限值的样本。训练窗口按**决策时点（bar）**计数，而不是按面板行数：取最近 `train_window_bars` 个不同的已成熟 30m 时间戳，并纳入这些时间戳上全部合格标的（同一时间戳的整条截面）。重训间隔同样按配置的决策 bar 数、以**交易日**计。默认重训频率与窗口：

| 周期 | 重训频率 | 训练窗口 |
| --- | --- | --- |
| 30 分钟 | 每 5 个交易日（40 根决策 bar） | 480 个已成熟 30m 决策时点（约 60 个交易日） |
| 日线 | 每 5 个交易日 | 45 个交易日 |
| 月线 | 每 12 个月 | 60 个月 |

以上默认参数可在策略配置或 CLI/Python 预设中覆盖（Web「因子组合与对比」页保存纯因子清单）。LightGBM 以确定性参数运行（单线程、固定种子），保证相同输入逐位可复现。

## 预设驱动

日线与 30 分钟策略的因子子集（及 CLI/API 预设中的标签类型、训练窗口、top-k）可通过预设配置（1M 预设延至 v0.6）。在日线路径下，新增一个通过因子风洞的因子后，无需改策略代码即可得到新变体并做消融对比；30 分钟策略也可通过预设直接选用新通过风洞的 30m 或 1d 插件因子（30m/1M 消融对比与 SHAP 规划至 v0.6）。

## 命令

```bash
millionaire strategy list --json
millionaire strategy check LightGBM30mStrategy --start 2024-01-01 --end 2024-12-31 --json
millionaire strategy init my_breakout --template rule_30m --json
millionaire backtest run --strategy my_breakout --start 2024-01-01 --end 2024-12-31 --json
millionaire strategy check --backtest <portfolio_id> --json
```

注意：`strategy check <策略名>` 当前面向内置策略类名；自定义用户策略请先跑完回测后用 `strategy check --backtest <portfolio_id>`，或在 Web 策略列表的「风洞验证」列选择一次已完成的回测验证/ Web AI 策略工坊中校验。部署放行本身由实现资格与合法性决定，官方内置且只用内置因子无需本地重跑；用户策略只需一次结构身份匹配的 `PASS`，之后更换合法区间/本金/费用无需重跑。模板：`lightgbm_1d`、`lightgbm_30m`、`lightgbm_1m`、`monthly_ma`、`rule_30m`、`rule_rotation`。

## 当前实现状态

| 能力 | 状态 |
| --- | --- |
| 三策略命名、`BAR_INTERVAL`、`REQUIRED_DATASETS` | 已实现（v0.5-003） |
| 月线策略与下月截面秩标签（含 purge） | 已实现；月末特征面板按信号月因果重建，LightGBM 单线程确定性训练（1M 预设延至 v0.6） |
| 30 分钟 T+1 标签与成交时点可卖判定 | 已实现（模块 + 手算对拍） |
| 策略风洞 S1–S5 与仿真硬门禁 | 已实现；日线、30 分钟和月线均可由本地行情签名后在隔离子进程重检，S2–S5 由真实回测引擎执行；1M 使用真实月末交易日和次月首个交易日 09:30 开盘执行，月度意图执行路径之外的 1M 策略和未具备真实行情/完整预热的组合保持 `INCONCLUSIVE` |
| 策略 CLI 与规则模板 | 已实现 |
| 30 分钟策略的 ML 训练面板与预设支持 | 已实现：支持预设/默认 30m 内置/插件因子与 1d 内置/插件因子、全槽位 `d-1` 对齐、null 行剔除、T+1 标签、purge、`embargo_bars` 隔离带（默认 1，随模型 provenance 记录）、单线程确定性 LightGBM 截面排序 |
| 30m 与日线一致性检查（D-42） | 已实现：数据源启用/向导/数据风洞及 30m 策略详情与回测报告展示非阻塞黄色 `WARN` 徽章 |
| Shadow-Run 逐 bar 与重启幂等 | 30m 策略每个已闭合槽位发布决策（`engine=LightGBM`、目标与排名），Shadow 逐槽位落盘；进程重启后从最近已闭合槽位继续，不重发委托、不漏算窗口（`test_shadow_30m_ml.py`） |
| 三策略 Shadow-Run 对照证据 | 已实现：三个内置 ML 策略在离线样本上跑真实 paper 路径并发布逐槽位决策（`shadow_report`，`test_strategy_parity.py`） |
| 回测与仿真逐笔一致 | 已实现：同一区间、同一费用下，回测与 paper 回放的每笔成交（标的/方向/数量/价格/费用）逐笔相同（`parity_report`，`test_strategy_parity.py`） |
| 30 分钟单槽位耗时 | 实测 p95 约 52 ms（预算 5 s），整日 8 槽位约 381 ms（`test_strategy_timing_budget.py`） |

## 相关

- [策略风洞](strategy-wind-tunnel.md)
- [编写和发现策略](strategies.md)
- [因子与 LightGBM](factors-and-ml.md)
- [成交时序与策略防呆](execution.md)
- [数据集与 Provider](data-providers.md)
