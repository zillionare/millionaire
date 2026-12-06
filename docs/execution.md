# 成交时序与策略防呆

策略作者需要明确什么时候形成信号、什么时候允许成交，以及下单时哪些数据已经可得。框架负责执行固定周期和交易条件，策略通过标准 Broker 接口表达买卖意图。

## 周期是策略的固有属性

新策略显式声明 `BAR_INTERVAL = "1d"` 或 `BAR_INTERVAL = "30m"`。运行器会检查策略声明、运行周期以及 `bar_interval` 配置是否一致。日线策略不能在启动时换成 30 分钟，反过来也一样。

例如，`LightGBM1DStrategy` 是日线截面选股策略，`LightGBM30mStrategy` 是独立的 30 分钟截面选股策略（具备专属 30 分钟因子、T+1 次日首根 bar 标签与 `d-1` 日线对齐规则；规则类 30 分钟示例见 `rule_30m` 模板），不是把前者切换一个参数得到的分钟版。如要研究另一个周期，应创建新的策略类，重新选择因子窗口、训练标签和验证样本。

这一约定让策略只处理自身的一种节奏，不必为任意运行时周期分支编写逻辑，也避免把“20 日均线”误执行成“20 根 30 分钟线”。

## 两种常用成交模型

| 模型 | 回测中的含义 | 仿真中的对应行为 |
| --- | --- | --- |
| `fill_mode="next_open"`（默认） | 在信号 bar 结束后保留意图，于下一 bar 开盘模型执行 | 通过持久化意图队列等待下一可交易时段，覆盖午休和跨交易日 |
| `fill_mode="cheat_on_close"` | 用本 bar 数据形成信号，按同一 bar 的收盘模型撮合 | 收盘前 n 分钟（默认 3，即 14:57）用当时可见行情计算并提交 |

日线收盘模型示意：

```text
回测：T 日历史 bar（含最终 close） → 计算信号 → 按 T 日 close 模型成交
仿真：T 日收盘前可见行情        → 计算信号 → 提交委托 → 等待可执行行情
```

cheat-on-close 是一个明确的建模假设。最终收盘价事前并不可知，实盘排队成交也无法保证；因此不能用此模型证明策略可以提前知道收盘价或保证按该价格成交。模型训练标签只能用于已完成训练样本，不能成为决策时的输入特征。

新策略建议明确设置 `fill_mode`，不要依赖旧策略未声明时的兼容行为。旧配置中的 `cheat_on_close`、`fill_timing`、`stamp_tax`、`slippage_pct` 与 `auction_epsilon` 仍可读取，但界面统一只暴露 `fill_mode` 与 `slippage`（默认 `0.001`）；滑点在两种成交模式下都按买入上浮、卖出下浮计入成交价。传统 `stamp_tax` 会统一折算入 `stamp_duty` 计费（覆盖回测、影子盘、风洞、仿真部署与重启）；同时传入数值冲突的别名字典键（如 `fill_mode` 与 `fill_timing`/`cheat_on_close`、`stamp_duty` 与 `stamp_tax`、`slippage` 与 `slippage_pct`）会直接抛出 `ValueError` 拒绝静默选一。

`fill_mode`/`fill_timing` 的解析优先级为：显式 `fill_mode` > `fill_timing` > `cheat_on_close` > 策略类属性 > `default_config()`。回测、仿真、实盘和影子盘共用同一份解析结果。

**决策时点是"收盘前 n 分钟"。** `cheat_on_close` 的决策时刻 = 交易日历收盘时间（`Calendar.session_close_time`，默认 A 股 15:00，支持提前收盘日历覆盖） − `n` 分钟，`n` 默认 `3`（即 14:57）；代码不再把 14:57 写死。`n` 的解析优先级为：`config["cheat_on_close_lead_minutes"]` > 策略类属性 > `default_config()` > 全局设置 `cheat_on_close_lead_minutes`。校验：`n` 须为整数（不含布尔值）且 `1 <= n <= 360`，在 `config`/策略类/`default_config()` 中声明非法值会直接抛出 `ValueError`（仅损坏的旧全局持久态会回退至默认值 `3`）。**30 分钟策略在 v0.5 显式禁止开启收盘价成交（`cheat_on_close`，计划于 v0.6 设计后再开放）**，配置或类声明使用都会直接报错拒绝；此外，30 分钟策略在全部 8 个闭合槽位（含 15:00 槽位）读取日线特征时均固定对齐前一已收盘交易日（`d-1`，`include_forming_bar=False`）。

**`auction_close` 与 `close` 已合并。** `fill_timing="auction_close"`、`fill_timing="close"` 与 `cheat_on_close=True` 都解析为同一个 `cheat_on_close` 计划，`ExecutionPlan.variant` 只剩 `next_open` / `cheat_on_close`。全局应用设置中的旧 `cheat_on_close_time` 持久化值直接忽略、不迁移，统一改用全局 `n`（默认 `3`）；而历史已保存回测记录在恢复时仍会保留原持久化的 `cheat_on_close_time`，不会被全局默认 `n` 覆盖，也不会向原回测 `config` 注入 `cheat_on_close_lead_minutes`。当前版本 Web 设置页暂未提供 `n` 的表单入口，如需自定义请在策略 `config`、策略类属性、`default_config()` 或应用状态配置中显式指定 `cheat_on_close_lead_minutes`。

收盘集合竞价窗口（`auction_start_time` 至 `session_close_time`，默认 14:57–15:00；委托截止 `auction_order_deadline` 为收盘前 1 分钟）是**交易所规则**，与 `n` 无关：由"收盘时间 − 竞价时长（3 分钟）"导出，只用于撮合规则，不参与决策时刻的计算。`n=5` 时决策时点是 14:55，竞价窗口仍是 14:57–15:00。`auction_epsilon` 原本是竞价限价缓冲，为了不改动历史回测的数值，`resolve_slippage` 在缺少 `slippage`/`slippage_pct` 时仍把它作为最后的滑点回退；实验契约与执行路径读取同一个值。

## 框架检查什么

- **T+1 与可用持仓**：当日买入股份不能当日卖出；可用数量与总持仓分开保存。
- **资金与数量**：可用现金、委托数量、费用和买入整手约束由交易路径校验。
- **涨跌停撮合**：采用保守的涨停买入/跌停卖出限制，不以历史最高最低价假装获得排队成交。
- **周期冲突**：启动前拒绝与策略固有周期不一致的配置。
- **提交与恢复**：通过稳定订单意图标识和对账减少重试导致的重复下单。

停牌时可以仍有原持仓，但回测撮合会在 `price_status == "suspended"`、`volume <= 0` 或缺失 `close` 时显式拒绝成交（`TradingHaltedError`），绝不凭空产生正常成交。未成交、部分成交、拒单和撤单是不同状态，不能把下单返回理解为全部成交。

## 当前边界

这些规则需要正确的行情、涨跌停价和交易日历。当前 Paper（主要对买单校验 `volume == 0` 停牌）和独立模拟柜台在缺少有效涨跌停或停牌字段信息时仍有跳过限制的路径；自定义数据/柜台接入必须验证该情形，本版不作“不可能绕过交易规则”的绝对承诺。

本页的防呆是标准执行路径的合同，也不代表框架已实现对任意 Python 策略的通用审计。进入仿真前须通过[策略风洞](strategy-wind-tunnel.md)本地行情重检；源码树另提供未来扰动、随机对照和关键变异的离线审计入口，但只覆盖已注册的检查路径，见[策略与因子审计](strategy-audit.md)。
