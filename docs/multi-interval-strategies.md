# 多周期机器学习策略

Millionaire 内置三个周期的 LightGBM 策略，并让它们共用同一套预设、消融、SHAP 与 Shadow-Run。三个策略都是实战级实现，不是演示品。

## 三个内置策略

| 周期 | 类 | `BAR_INTERVAL` | 决策时点 | 执行时点 |
| --- | --- | --- | --- | --- |
| 日线 | `LightGBM1DStrategy` | `1d` | 每日收盘 | 次日开盘 |
| 30 分钟 | `LightGBM30mStrategy` | `30m` | 每根闭合 30m bar | 下一根 bar 开盘 |
| 月线 | `LightGBM1MStrategy` | `1M` | 已闭合月份最后交易日收盘 | 下月首个交易日开盘 |

三者共用同一份决策代码路径：回测、Shadow-Run 与仿真之间没有“仅回测”的捷径分支。

## 30 分钟策略：T+1 是可实现性的核心

30 分钟机器学习最容易被写错的地方是 T+1。内置策略按以下口径实现，可作为自写分钟策略的参照基线：

- **决策**：每个交易日 8 个闭合槽位（10:00、10:30、11:00、11:30、13:30、14:00、14:30、15:00）各决策一次；forming bar 永不触发。
- **池内截面排序**：每个槽位对标的池内候选打分并排序，选 top-k。
- **标签**：入场为信号 bar 的下一根 bar 开盘（15:00 槽位顺延到下一交易日首根）；退出为**入场日的下一交易日首根 30 分钟 bar 开盘**；标签 = 退出价 / 入场价 − 1。禁止用当日内往返收益作标签。
- **卖出**：持仓在最早可卖时点（次日首根 bar 开盘）按上一交易日 15:00 的排名决定去留；可卖数量用**成交时点**的 `avail` 判定。当日买入的仓位当日不可卖，卖单不发出，而不是发单后被 Broker 拒。
- **涨停买入、跌停卖出**（含跌停开盘）按 `limit_price` 视为不可成交，记录为未成交意图并在下一根 bar 重新决策；限价缺失时不推算。

默认标的池是固定的 30 只沪深标的（与初始化向导“仅示例标的”档位同一份名单），默认回测区间为最近 1 年；池规模限制在 20–50 只。

### 跨周期因子

30 分钟策略可以用**前一交易日的日线因子**：d 日收盘后的日线因子从 d+1 日首根 30 分钟 bar 起才参与决策。月线策略用月末采样的日线因子。对齐规则写入预设与指纹，改动即 `STALE`。

细周期因子用于粗周期策略（例如把 30 分钟因子用于日线策略）**不支持**，注册时会明确拒绝。

## 训练不泄漏

滚动训练只使用**标签退出时点早于当前决策时点**的样本（purge），必要时加隔离带（embargo）。默认重训频率与窗口：

| 周期 | 重训频率 | 训练窗口 |
| --- | --- | --- |
| 30 分钟 | 每 5 个交易日 | 480 根 30m bar |
| 日线 | 每 20 个交易日 | 750 个交易日 |
| 月线 | 每 12 个月 | 60 个月 |

以上都可在预设中覆盖。LightGBM 以确定性参数运行（单线程、固定种子），保证相同输入逐位可复现。

## 预设驱动

因子子集、标签类型、训练窗口、top-k 与跨周期采样都通过预设配置。新增一个通过因子风洞的因子后，无需改策略代码即可得到新变体并做消融对比。

## 命令

```bash
millionaire strategy list --json
millionaire strategy init my_breakout --template rule_30m --json
millionaire strategy check my_breakout --start 2024-01-01 --end 2024-12-31 --json
millionaire backtest run --strategy my_breakout --start 2024-01-01 --end 2024-12-31 --json
```

模板：`lightgbm_1d`、`lightgbm_30m`、`lightgbm_1m`、`monthly_ma`、`rule_30m`、`rule_rotation`。

## 当前实现状态

| 能力 | 状态 |
| --- | --- |
| 三策略命名、`BAR_INTERVAL`、`REQUIRED_DATASETS` | 已实现（v0.5-003） |
| 月线策略与下月截面秩标签（含 purge） | 已实现；月末特征面板按信号月因果重建，LightGBM 单线程确定性训练 |
| 30 分钟 T+1 标签与成交时点可卖判定 | 已实现（模块 + 手算对拍） |
| 策略风洞 S1–S5 与仿真硬门禁 | 已实现；S2–S5 由真实回测引擎执行（`quantide/service/strategy_engine.py`，离线样本、隔离子进程） |
| 策略 CLI 与规则模板 | 已实现 |
| 30 分钟策略的 ML 训练面板 | 已实现：五个 30m 内置因子 + 前一日日线因子、T+1 标签、purge、单线程确定性 LightGBM 截面排序 |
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
