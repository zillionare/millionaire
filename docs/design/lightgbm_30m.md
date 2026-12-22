# 30 分钟机器学习策略合同

`LightGBM30mStrategy` 是一个完整的 30 分钟机器学习策略：每个已闭合槽位对池内标的做截面排序，持有排名靠前的少数标的。它不是生命周期示例，也不依赖日线模型先选池。

## 运行依赖

LightGBM 是策略的硬运行时依赖：`lightgbm` 包在模型首次拟合（`MinuteRankModel.fit()`）时按需导入，不可用时会直接抛出 `ModuleNotFoundError`。缺少依赖时，策略不得改用确定性分数、不得完成回测，也不得产生影子/仿真结果。运行时和回测失败会持久化，并通过运行时状态和系统风险事件界面暴露。

安装可选依赖 `ml30m`：

```text
python3 scripts/install.py --ml30m
```

或使用已激活环境：

```text
python -m pip install -e ".[ml30m]"
```

## 决策

- 每个交易日 8 个已闭合槽位（10:00、10:30、11:00、11:30、13:30、14:00、14:30、15:00）各决策一次；形成中的 bar 永不触发决策。
- 决策所需数据不足（缺 30m bar、缺前一交易日日线因子、标的停牌）时跳过该标的并记录原因，不静默填充。
- 默认标的池是 `quantide/data/datasets/example_pool.py` 的 `EXAMPLE_POOL_30M`（30 只沪深标的），池规模限制在 20–50 只，越界直接拒绝而不是静默截断。

## 特征

- **预设与插件驱动（`SUPPORTS_FEATURE_SELECTION = True`）**：默认组合 `DEFAULT_FEATURES` 包含 5 个内置 30m 因子与 5 个默认日线因子（`rev_5d_shrink_vol`、`ma20_slope`、`intraday_ret`、`overnight_gap`、`vol_ratio_5_20`）；也支持通过预设或配置选用任意 30m 内置/插件因子及任意 1d 内置/插件因子（通过 `compute_feature_panel` 计算，1d 列对齐为 `*_d1`）。
- **30 分钟内置因子**：`m30_open_return`、`m30_vwap_dev`、`m30_volume_ratio`、`m30_realized_vol`、`m30_limit_distance`（`quantide/factors/minute_factors.py`）。全部按 `asset` 分组、逐 bar 只用已闭合历史；`up_limit` 缺失时 `m30_limit_distance` 为 `null`。
- **日线因子（跨周期）**：全部 8 个闭合槽位（**含 `15:00` 槽位**）均固定对齐前一已收盘交易日（`d-1`，`alignment_rule = "d-1_calendar"`，`include_forming_bar = False`）——d 日收盘值从 d+1 日全天 30 分钟槽位起才出现，绝不在当日 15:00 引入当晚日线。

## 标签与训练

- 标签是 T+1 下真实可实现的收益：入场取信号 bar 的下一根 bar 开盘价，退出取**入场日的下一交易日首根 30 分钟 bar 开盘价**；退出日无 bar 时标签为 `null`，不顺延。禁止以当日内往返收益作为标签。
- 训练只用**标签退出时点不晚于当前决策时点**的样本（purge），并在传入 `MinuteRankModel.fit()` 前剔除任何跨周期 `*_d1`/`*_d1_z` 列为 null/NaN/非有限值的样本行（不以 `0` 填充）；若某一决策槽位所有跨周期列全空则跳过当槽位（`awaiting_data`）。
- **隔离带 `embargo_bars`（默认 1）**：在 purge 之前，先按**已闭合决策槽位**把训练边界前移。令 `ordered_slots` 为面板中 `date` 去重、且不晚于当前决策时点的 bar 时间戳（升序）；`embargo_bars=0` 时边界就是决策时点本身（等价于上面的 purge）；`embargo_bars>0` 时若 `len(ordered_slots) <= embargo_bars` 则训练集为空（`fit` 抛 `InsufficientMinuteTrainingData`），否则**退出时点上限取 `ordered_slots[-(1+embargo_bars)]`，任何 `exit_date` 晚于该上限的样本在切窗口前被剔除**。例如 10:00 重训时 `embargo_bars=1` 会把 15:00 槽位（其退出恰为 10:00 这根 bar）整批约 8 根样本挡在训练集之外，避免标签边界与决策 bar 重叠。随后才取最近 `train_window_bars` 个成熟的决策时间戳。该值随 `MinuteRankModel.provenance()["embargo_bars"]` 记录；`_history_bars()` 在 `embargo_bars>0` 时额外多取 `SLOTS_PER_SESSION + embargo_bars` 根，使前移后的窗口仍能填满。
- **训练窗口按决策时点（bar）计数，而不是按面板行数**：在 purge、隔离带与跨周期有效性过滤之后，取**最近 `train_window_bars` 个不同的已成熟 30m 时间戳**，并纳入这些时间戳上**全部合格标的**的样本行（同一时间戳的整条截面）。默认 `train_window_bars=480`，即约 60 个交易日（每日 8 个已闭合槽位）；`tail(N)` 行会把 480 根错缩成约 2 个交易日，属于计数口径错误。窗口切分后再按 `(date, asset)` 排序，保证同分/同输入的确定性顺序；窗口只由决策时点之前已成熟的标签构成，不含任何未来输入。
- **重训间隔按配置的决策 bar 数计**：默认每 `retrain_bars=40` 个决策 bar 重训一次（40 根 ≈ 5 个交易日），以交易所日历的**交易日**计，周末与假日不虚增决策 bar。
- **日线因子取数覆盖预热**：日线取数起点锚定在实际拉取到的最早 30m bar，并再向前多取 `DAILY_WARMUP_SESSIONS=25` 个交易日对应的日历日（约两倍加节假日余量），保证窗口首个决策 bar 的 `ma20_slope`/`vol_ratio_5_20` 等日线因子已预热、不为 `null`。
- LightGBM 固定 `deterministic=True`、`n_jobs=1`、`force_row_wise=True` 与 `random_state=42`，保证同一输入逐位可复现。

## 执行

- 卖出只针对**成交时点**的可卖数量；当日买入的仓位当日 `avail=0`，因此根本不发卖单，而不是发单后依赖 Broker 拒单。
- 成交口径默认沿用 `next_open`；同一标的不重复挂单。内置策略的受信入口支持在收盘窗口使用 `cheat_on_close`，其他 30 分钟策略继续使用 `next_open`。
- 涨停买入、跌停卖出（含跌停开盘）按 `limit_price` 视为不可成交，记录为未成交意图，下一根 bar 重新决策。

## 回测、Shadow-Run 与仿真

回测、Shadow-Run 与仿真使用同一份决策代码，没有“仅回测”的捷径分支。30 分钟 Shadow-Run 逐已闭合槽位回放，并把每个槽位的决策落盘为信号；进程重启后从最近已闭合槽位继续，不重发委托、不漏算已关闭窗口。

回测与运行时共用同一份 30 分钟历史库。回测提交前会按策略配置的标的与区间检查是否存在已收盘的 30 分钟 K 线：完全没有数据时任务以中文错误失败并提示补齐分钟行情，不能把空数据当成“无信号”的 0 成交成功。预检不会自动拉取全市场分钟数据，也不会用日线或未收盘 K 线伪造分钟线。

进入仿真前必须通过基于本地 30m 签名行情（`local-30m:`）的策略风洞（S1–S5）并持有当前指纹与一致参数的 `PASS`（由真实回测引擎执行，含完整声明预热 `WARMUP_SESSIONS = 80` / `train_window_bars // 8 + 20`、停牌状态、日线参考帧及 PIT `index_weight` 切片；通过 `--backtest <portfolio_id>`、`--start/--end` 或 Web 策略列表「风洞验证」触发）。离线样本验证结果标注 `evidence: offline_sample`（`paper_eligible=False`），不可用于清除仿真门禁。此外，30m 策略详情与回测报告页面若检测到 30m/日线口径差异，会展示非阻塞黄色一致性 `WARN` 徽章（不阻断回测与仿真放行）。

## 相关

- [多周期机器学习策略](../multi-interval-strategies.md)
- [策略风洞](../strategy-wind-tunnel.md)
- [因子与 LightGBM](../factors-and-ml.md)
