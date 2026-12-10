# LightGBM1DStrategy 决策合同

`LightGBM1DStrategy`（`STRATEGY_ID = "LightGBM1DStrategy"`、`BAR_INTERVAL = "1d"`、`WARMUP_SESSIONS = 80`、`ATTRIBUTION = "shap"`、`SUPPORTS_FEATURE_SELECTION = True`，依赖数据集 `REQUIRED_DATASETS = ("bars:1d", "security_list", "st_status", "limit_price", "adj_factor")`）是日线截面选股策略。每个决策日的目标组合就是当日的 `top_k` 选择：

1. 仍在 `top_k` 中的持仓保留；
2. 不在 `top_k` 中的可用持仓全部卖出并实现收益；
3. 每个入选但尚未持有的证券买入。

策略不使用固定持有天数、价格障碍或任何内置风险程序。通用 `RiskStrategy` 和回测风险叠加框架仍可供显式选择宿主注册适配器的策略使用。

## 训练标签

模型默认使用原始前瞻收益标签 `raw_return`（`future_n_trading_day_close_return`），并支持切换截面口径：

```text
raw_return  : close[t + N 个交易日] / close[t] - 1
excess_mean : raw_return 减去当日合格截面均值
cs_rank     : 同日截面平均序位归一化至 [-0.5, 0.5]（任一成员未成熟时整日剔除）
```

若证券在退出日停牌或缺失收盘价，标签严格保持 `null`（不前向填充）。标签只在模型训练内部创建；训练输入严格截断在信号日之前，因此信号日的行不能使用未来收盘价。`future_return_horizon` 控制该标签的 `N`；它是建模参数，不定义卖出或持有规则。

## 因子数值口径

- 均线排列的每一票都是严格大于；20 日均线走平不触发支撑反弹。在比较复权价格、均线和支撑区间边界时，差值不超过两者绝对值较大者的 `4 × float64 机器精度` 视为相等。含等号的区间边界仍计入；不对价格列、均线列或模型分数整体取整。
- 在多标的日截面中，`ma_alignment` 按 0–3 票、`rs_market_rank` 按含并列的半名次计算均值和样本方差，再换回原因子单位，照常做三倍标准差截尾和 Z-score。这样同一组离散观测不会仅因求和顺序不同而跨过树的分裂阈值。对裁剪后不再落在当前名次网格上的百分位，保留原始数值，不重新选股排名。

## CE 打包说明

CE 保留通用 `RiskStrategy` 接口和回测风险叠加框架，但不包含任何私有风险程序实现。私有学习包安装后通过通用风险程序注册表注册自己的适配器。没有注册适配器时，风险选择为空；无法解析的持久化 ID 会显示为不可用/阻断，而不是静默替换。
