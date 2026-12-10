# RC1 七策略独立复核报告与问题修复追踪

- 更新时间：2026-12-10 JST
- 被测基线提交：`4f7a15035bd713d4f23dbcc18d4644c1f501e290`（分支 `fix/v06-verified-integration`）
- 输入快照：`tests/assets/strategy_certification/ce-strategy-input-v1-rc1.zip`（2,602,920 B，SHA-256 `e3d822bd724e7320d4b56feed2903ce1bd7e0753fe481633f93f4df70c6c2db2`，211 张表哈希与行数均已核对）
- 冻结预期摘要：
  - 四个规则场景（`FROZEN-PHASE1.json`）：SHA-256 `9eed13330cdebd4fc3727e5ac9ea3ac27acc3cc65cfad5abdf472ea4b8b2fc9c`
  - `LightGBM1MStrategy`：SHA-256 `a7eca1834799bf5bc51ab7d2c20cb5f8336e1a08a4030864deb26259f4fe002b`
  - `LightGBM30mStrategy`：SHA-256 `0d05ca13473816ec2397b9974711e14eaa25160f848db60d9a689d93ac44f0a3`
  - `LightGBM1DStrategy`（`SHA256SUMS.txt`）：SHA-256 `b6c3541dbdeff51f6dc17922c595c3a2943a7c645429101f2149971234656160`（参考脚本 `ref_lgbm1d.py` SHA-256 `090d1f7fa0f1326be71432926feff2d01b827c6d108069adbed52db9a458d13b`）
- 外部证据目录（均在源码树外）：
  - `/private/tmp/millionaire/86bf9d000c05/rc1-review/`
  - `/private/tmp/millionaire/86bf9d000c05/antigravity-review-20261210/`
  - `/private/tmp/millionaire/2eea02a434c1/rc1-continuation.l14g10/`（本轮续验；旧冻结文件保持只读）

---

## 0. 七策略独立复核总表（基线 `4f7a150`）

| 策略 | 信号 | 交易 | 日终损益 | 指标 | 复核结论与备注 |
|---|---|---|---|---|---|
| `DualMAStrategy` | PASS | PASS | PASS | PASS | 与独立参考及公开基准 `dual_ma_2024.backtest.json` 逐笔/逐日完全一致 |
| `MonthlyMAStrategy` | PASS | PASS | PASS | PASS | 165 个交易日（含非月末无动作日）、月末意图与次月首日开盘执行完全一致 |
| `RuleRotationStrategy` | PASS | PASS | PASS | PASS | 36 个交易日排名、T+1、换仓与日终估值完全一致；指标含末日框架清仓费（见 R8） |
| `Rule30mStrategy` | PASS | PASS | PASS | PASS | 36 天 × 8 槽金叉/放量过滤与成交一致（该样本未触发跨午休/跨周末成交，见覆盖边界说明） |
| `LightGBM1DStrategy` | **FAIL** | **FAIL** | **FAIL** | **FAIL** | **阻断级策略缺陷（R1）**：面板缓存右边界写成 `fetch_end` 导致 229/241 天复用陈旧数据；框架撮合与日终账本本身零误差 |
| `LightGBM1MStrategy` | PASS | PASS | PASS | PASS | 11 个月末决策日与 230 个非决策日完全一致；存在未触发的参数/退化缺陷（见 R7） |
| `LightGBM30mStrategy` | PASS | 生产口径 PASS / 声明口径 **FAIL** | 生产口径 PASS | 生产口径 PASS | 特征与 80 槽完整排名全同；`invest_amount` 未生效（R2）、`embargo_bars` 未读取（R3）、`m30_vwap_dev` 量纲差 10 倍（R4） |
| 跨宿主时区一致性 | PASS | PASS | PASS | PASS | 七策略在 `Asia/Shanghai`、`Asia/Tokyo`（及 `UTC`、`America/New_York` 抽检）下 `orders/trades/positions/assets/metrics` 逐格全同 |

---

## 1. 已确认缺陷与修复追踪清单

> 修复分工：规划与验收由复核方负责，代码修改由本机 Claude 执行；每通过一项独立验收即在此表与对应小节标记为 `[x] 已完成`。

| 编号 | 状态 | 级别 | 所属层 | 摘要 |
|---|---|---|---|---|
| **R1** | `[x] 已修复；rc1-daily-v2 为唯一正式基准` | 阻断 | 策略（1D） | `LightGBM1DStrategy` 回测面板缓存右边界误设为 `fetch_end`，导致 229/241 天复用陈旧截面与陈旧训练样本 |
| **R2** | `[x] 已完成` | 高 | 策略（30m） | `LightGBM30mStrategy` 声明的 `invest_amount` 未生效，实际按 `cash × 0.98 / 空槽数` 下单 |
| **R3** | `[x] 已完成` | 中 | 策略（30m） | `LightGBM30mStrategy` 声明的 `embargo_bars` 参数未被任何代码读取或执行 |
| **R4** | `[x] 已完成` | 中 | 因子（30m） | `m30_vwap_dev` 未换算存储单位（千元 / 手），原始因子值约为 `10 × close / VWAP − 1`（偏大 10 倍） |
| **R5** | `[x] 已完成` | 中 | 可观测性（1D） | `LightGBM1DStrategy` 未对外暴露每次重训的实际成熟样本起止日期、样本行数、标的数及全截面排名 |
| **R6** | `[x] 已完成` | 中 | 策略（1D） | `LightGBM1DStrategy` 在 `use_lightgbm=True` 下缺依赖或样本 `< 30` 行时静默降级为岭回归 `Prior-Ridge` |
| **R7** | `[x] 已完成` | 中 | 策略（1M） | `LightGBM1MStrategy` 的 `min_history_months` 未生效、`monthly_rank_labels` 未显式传 `as_of`、以及 `RankMean` 退化排序全 0 分 |
| **R8** | `[x] 已完成` | 低 | 文档 | `docs/backtesting.md` 未说明回测期末自动清仓（时点、滑点/税费计入指标）及末日 T+1 锁定仓位不清仓规则 |

---

## 2. 各问题根因、实测证据与修复验收标准

### R1 — 缓存和三项因子数值缺陷已修复；正式基准为 `rc1-daily-v2`

**最终续验（工作树基于 `0b78b28`）**。先只替换真实回测的标准化特征，不替换训练、预测、交易及费用代码：注入原冻结参考特征后，241/241 天完整排名及 227/227 笔策略成交复现。再交叉交换训练和预测输入，并分别替换单列，定位 `ma_alignment`、`rs_market_rank` 的离散截面矩，以及 `ma20_support_bounce` 的均线方向和区间比较。没改训练参数、持仓逻辑、撮合、税费或原冻结文件。

- **可手算的反例**：601318.SH 在 02-06 的五个收盘价为 19.89、19.87、19.86、19.86、19.87，均值与末价相等，旧生产有时误投「高于均线」一票。12-05 的 000338.SZ 收盘与 MA5 同为 21.66，MA10 为 21.716，MA20 为 21.918，精确值应为 0 票，旧冻结却给 1 票。因此不能以复现旧排名作为唯一正确性标准。
- **修复口径**：严格大于不含数值平局，含等号的支撑边界仍含平局。只在离散票数或半名次网格上用整数矩计算原单位的样本方差、截尾和 Z-score，其他连续因子、模型评分与排名规则不取整。精度定义见 `docs/design/lightgbm_1d.md`。
- **独立验收**：`tests/certification/daily_oracle.py` 用 Decimal/Fraction 从行情独立计算，不导入生产代码。全年 241/241 天的 30 股完整排名、229/229 笔策略成交和 4/4 笔末日清仓一致；241 天清仓前现金/市值/权益最大绝对误差低于 `6e-11` 元，清仓后末日权益双方均为 `2,061,290.25757` 元，五项显示指标一致。
- **正式交付（2026-12-11）**：正式预期仅取 `tests/assets/strategy_certification/lightgbm_1d/manifest.json` 标识的六个文件；行情、重建和生产端回归命令见 `tests/assets/strategy_certification/README.md`。执行无需以下历史调查的临时目录，也不会把运行结果写回基准。策略修复单独通过 580 项相关测试。本结论限上述日频场景，不替代全库或三平台门禁。

- **位置**：`quantide/strategies/example/lightgbm_1d.py` `_cache_backtest_feature_panel`（81–107 行）与 `_ensure_backtest_panel`（681–764 行）。
- **根因**：
  1. `_ensure_backtest_panel(signal_date)` 计算 `fetch_end = self._panel_end_for(signal_date)`（回测模式下为 `signal_date + universe_rebalance_days`，即往后 20 个交易日），再调用 `self._load_bars(fetch_start, fetch_end)`。
  2. 回测 Broker 的 `BacktestOrders.get_bars_range` 通过 `causal_history_bound` 按虚拟时钟因果截断，实际返回的 `raw_panel` 最大日期仅为 `signal_date`（如 `2024-01-02`）。
  3. 但 `_cache_backtest_feature_panel` 与 `_PANEL_CACHE` 命中分支却将 `self._panel_end` 设为未截断的 `fetch_end`（`2024-01-30`）。
  4. 随后 20 个交易日（`2024-01-03`～`01-30`）均命中 `self._panel_start <= signal_date <= self._panel_end` 直接返回旧面板，导致 `_replay_panel` 的 `target_date` 卡死在 `2024-01-02`，4 次定期重训（`01-09`、`01-16`、`01-23`、`01-30`）也在同一份 `<= 2024-01-02` 数据上空转；且实盘路径（`_bt_end is None`）和 `<= 10` 只标的轻量路径（`_use_pull_bars`）均为每日刷新，破坏了回测与实盘的一致性。
- **场景 5 实测偏离**：
  - 首日 `2024-01-02` 信号及 `2024-01-03 09:30` 首批 5 笔买单与独立参考逐股、逐手、逐分完全一致（Top-5 得分差 `0.0`，费用差 `≤ 3.6e-15` 元）。
  - **第一处信号偏离**：`2024-01-03 15:00`（预期 `data_cutoff=2024-01-03`，实际 `2024-01-02`）；全年 241 个交易日仅 12 天 `data_cutoff == signal_date`，229 天过期。
  - **第一处成交与账本偏离**：`2024-01-08`（漏执行 `01-05` 信号触发的卖 `000858.SZ` / 买 `000651.SZ`）；全年预期策略成交 227 笔、总收益 `106.23%`，实际仅 129 笔、总收益 `28.37%`。
  - *注：12-09 旧认证报告误判 134 笔通过，系其 `oracle_1d.py` 照搬了 `panel_end = shift(signal_date, 20)` 缺陷逻辑。*
- **修复要求与验收标准**：
  1. 将选股池名单缓存（按 `universe_rebalance_days` 周期保留 `universe_assets`）与特征面板缓存解耦：`self._panel_end` 必须取缓存面板实际包含的最大日期 `self._cached_norm_panel["date"].max()`；`_PANEL_CACHE` 键或命中条件必须确保面板最大日期覆盖 `signal_date`。
  2. 检查并对齐 `_ml_explanation.py` 的归因重放上下文，保证归因与修复后的回测一致。
  3. 新增 `> 10` 只标的（走 `_replay_panel` 路径）的多日 `BacktestRunner` 回归单测，断言逐交易日 `data_cutoff == signal_date`；重跑 RC1 场景 5 与冻结预期 `forming_safe` 对拍通过。

### R2 — `[x] 已完成`：`LightGBM30mStrategy` 的 `invest_amount` 不生效

- **位置**：`quantide/strategies/example/lightgbm_30m.py` `_buy_targets`（556–584 行）。
- **根因与实测偏离**：`PARAMS` 与 `__init__` 均声明并保存 `self.invest_amount = 100_000`，但 `_buy_targets` 固定按 `budget = float(self.broker.cash) * 0.98 / empty_slots` 下单。场景 7 首笔 `2024-11-11 10:00` 买入 `000002.SZ` 按声明口径应买 4,100 股（`≤ 10` 万元），实际按约 32.67 万预算买入 13,600 股（成交额 `296,072` 元）。
- **修复要求与验收标准**：
  1. `_buy_targets` 中在 `self.invest_amount > 0` 时采用 `budget = min(self.invest_amount, float(self.broker.cash) * 0.98 / empty_slots)`（`<= 500` 元仍不下单）。
  2. 新增单测覆盖现金充裕（受 `invest_amount` 限制）与现金紧张（受 `cash * 0.98 / empty_slots` 限制）两种分支；重跑场景 7 对照冻结 `declared` 口径核验。

### R3 — `[x] 已完成`：`LightGBM30mStrategy` 的 `embargo_bars` 未被读取与执行

- **位置**：`quantide/strategies/example/lightgbm_30m.py`（115 行）与 `quantide/strategies/example/_ml_intraday.py` `training_rows`。
- **根因**：`PARAMS` 声明 `"embargo_bars": 1`，规格文档 `interfaces.md` §9 亦定义 `embargo_bars` 为“训练与决策之间的隔离带，默认 1”，但全仓无任何代码读取该参数，训练仅做 `purge_mask`（`exit_date <= as_of`）。
- **修复要求与验收标准**：
  1. `LightGBM30mStrategy.__init__` 解析 `self.embargo_bars = max(0, int(merged.get("embargo_bars", 0)))`，`_history_bars()` 预留 `self.embargo_bars` 余量，并传入训练筛选。
  2. `training_rows`（保持默认 `embargo_bars: int = 0` 兼容既有直接调用单测）在 `embargo_bars > 0` 时，在 `purge_mask` 基础上排除退出时点落在紧邻当前决策时点最近 `embargo_bars` 个交易槽位内的样本，并在 `MinuteRankModel.provenance()` 及文档 `docs/design/lightgbm_30m.md`、`docs/multi-interval-strategies.md` 明确记录。
  3. 新增单测断言 `embargo_bars=0/1/2` 对入选训练窗口上界的精确影响。

### R4 — `[x] 已完成`：`m30_vwap_dev` 原始值量纲错误

- **位置**：`quantide/factors/minute_factors.py` `m30_vwap_dev`（64–76 行）。
- **根因**：系统分钟与日线存储契约（`tushare_minute.py`、`consistency.py` D-42、RC1 `manifest.json`）统一规定 `amount` 为千元（`1000 CNY`）、`volume` 为手（`100 shares`），而 `m30_vwap_dev` 直接用 `cum_amount / cum_volume`（等于真实均价 / 10），导致场景 7 面板中 `m30_vwap_dev` 原始值均在 `8.96～9.04`（约 `9.0`）而非 `0.0` 附近。
- **修复要求与验收标准**：
  1. 在 `m30_vwap_dev` 中按存储契约换算真实均价 `vwap = (cum_amount * 10.0) / cum_volume`（即 `(amount * 1000) / (volume * 100)`），在函数文档字符串与因子说明中写明输入单位（`amount` 千元、`volume` 手）。
  2. 同步将手造分钟帧单测（如 `tests/ground_truth/datasets/test_minute_factors.py`、`test_lightgbm_30m.py` 等）的 `amount` 输入对齐到标准“千元 / 手”存储口径，并新增 RC1 实测样例单测（`close=23.06, volume=14547, amount=33545.382 -> 0.0`）。

### R5 — `[x] 已完成`：`LightGBM1DStrategy` 训练区间与完整截面排名可观测性缺口

- **位置**：`quantide/strategies/example/_ml_support.py` `_training_feature_panel` / `_fit_ml_model` 与 `quantide/strategies/example/lightgbm_1d.py` `_save_model_artifact` / `on_bar`。
- **根因**：训练实际入选的成熟样本起止日期（`train_start`、`matured_train_end`）、标签退出截止日（`exit_end`）、拟合行数（`fitted_rows`）和有效标的数（`fitted_assets`）在函数返回时丢弃；`ModelArtifact.train_end` 记录的是未剔除未成熟标签的 `panel_cutoff`（比最后成熟标签日晚 `horizon` 个交易日），易引起误解；且 `_decision` 未暴露完整截面排名。
- **修复要求与验收标准**：
  1. 在不破坏 `_model_due` 与既有 `ModelStore` 加载契约的前提下，记录并通过 `strategy.provenance()`、`ModelArtifact.extra` 及 `strategy._decision["provenance"]` 暴露 `train_start`、`matured_train_end`、`exit_end`、`panel_cutoff`、`fitted_rows`、`fitted_assets`，并在 `_decision` 中暴露完整截面排名（如 `full_ranking` 或完整分数映射）。
  2. 新增单测断言 `horizon=3, train_window=20` 时 `panel_cutoff`、`exit_end` 与 `matured_train_end` 的精确关系及行数/标的数。

### R6 — `[x] 已完成`：`LightGBM1DStrategy` 缺依赖或少样本时静默改用岭回归

- **位置**：`quantide/strategies/example/_ml_support.py` `_fit_ml_model`（665–669 行）。
- **根因**：`lightgbm_1d.py` 声明“机器学习策略固定使用 LightGBM，不开放用户开关”（实例固定 `self.use_lightgbm = True`），但 `_fit_ml_model` 在 `not _HAS_LIGHTGBM` 或 `len(x_train) < 30`（且 `>= 8`）时静默回退到 `_fit_ridge`（`"Prior-Ridge"`）。
- **修复要求与验收标准**：
  1. 当 `use_lightgbm=True` 时：若未安装 `lightgbm`（`not _HAS_LIGHTGBM`），直接抛出 `ModuleNotFoundError`（与 30m/1M 一致）；若成熟训练样本行数 `< 30`，抛出 `InsufficientTrainingDataError`（策略回测/实盘捕获后记录日志并跳过当次调仓，绝不静默切换为 `Prior-Ridge`）。
  2. 仅当内部测试显式传入 `use_lightgbm=False` 时保留 `_fit_ridge` 分支以兼容既有离线对照单测。
  3. 新增单测分别验证 `use_lightgbm=True` 下缺依赖抛 `ModuleNotFoundError`、样本 `< 30` 行跳过调仓且不产生 `Prior-Ridge` 决策。

### R7 — `[x] 已完成`：`LightGBM1MStrategy` 参数门槛、显式 `as_of` purge 与 `RankMean` 退化修复

- **位置**：`quantide/strategies/example/lightgbm_1m.py`（168–185 行）与 `quantide/strategies/example/_ml_monthly.py`（85–118 行）。
- **根因**：
  1. `min_history_months` 只存入属性与 `params`，`on_bar` 从未校验已闭合月数是否达标；
  2. `monthly_rank_labels(series, calendar)` 未显式传 `as_of=day`，防御性不足；
  3. `MonthlyRankModel` 在训练行 `< 20` 退化为 `RankMean` 时设 `self.weights = {"rank": ...}`，`rank()` 查找不存在的特征名 `"rank"` 恒得 `0.0`，导致所有标的同为 0 分、退化为按代码字典序选股，且策略仍会据此下单。
- **修复要求与验收标准**：
  1. `LightGBM1MStrategy.on_bar` 在已闭合月数 `< self.min_history_months` 时发布 `status="awaiting_data"`（记录 `waiting_on`）并跳过训练与调仓（同步检查并更新合成短窗口单测配置）。
  2. `on_bar` 显式调用 `monthly_rank_labels(series, calendar, as_of=day)`。
  3. 修复 `MonthlyRankModel.rank()` 无 booster 时的回退打分（按首特征如 `momentum` 排序而非全 0 分，保留 `MonthlyRankModel` 单元测试契约），同时在 `LightGBM1MStrategy.on_bar` 中若 `not self._model.ready`（样本不足未能拟合 LightGBM booster）则发布 `awaiting_data` 并跳过调仓，不以替身排序发单。
  4. 为上述三点分别补充单测。

### R8 — `[x] 已完成`：期末自动清仓与 T+1 锁定仓位估值规则补入文档

- **位置**：`docs/backtesting.md`。
- **根因**：框架 `BacktestBroker.stop_backtest()` 在回测结束时对 `avail > 0` 的可卖持仓按末日收盘价（计卖出滑点、佣金、过户费及印花税）自动清仓并计入报告净值与指标，而末日当日买入（`avail == 0`）的 T+1 锁定持仓不强制清仓、按末日原始收盘价重估计入期末权益；用户文档未说明此机制。
- **修复要求与验收标准**：在 `docs/backtesting.md` 中清晰补充期末自动清仓的触发时点、成交价格与滑点/税费口径、对绩效指标的影响，以及末日 T+1 锁定/停牌不可卖持仓的估值处理，并通过 `mkdocs build --strict --site-dir <artifacts>/site` 校验。

---

## 3. 样本固有覆盖边界说明（非代码缺陷，供后续夹具演进参考）

- RC1 `controlled` 合成行情固定 `adjust=1.0`、无停牌、无 ST、无开盘涨跌停封死，且各场景单笔金额较高（佣金均高于 5 元下限），因此本快照未覆盖：除权拆股展仓、开盘涨跌停拒单、滑点越过涨跌停带拒单、现金不足拒单及 5 元最低佣金分支（这些分支由仓库既有专项单测覆盖，不以 RC1 快照宣称覆盖）。
- `LightGBM1D` 场景 `universe_size=30` 等于 `pool30` 全池规模，故该场景不单独构成对全市场几千只股票随机抽样裁剪的证明。

---

## 4. 修复与独立验收记录

本轮在 `fix/v06-verified-integration`，基于 `e1a779f` 的未提交工作树续验；不是重新认证 `4f7a150` 二进制。场景 1–4 均重跑了生产回测与未注入追踪的对照，两者一致；相对 `FROZEN-PHASE1.json`，决策检查 588/588、委托/成交检查 28/28、账本行 339/339（含初始快照）、指标及区间字段 32/32 一致。明细见本轮外部目录 `rules/compare/`。

- **R1：缓存专项已验收；全年冻结对拍单独判定**。本轮复跑的 `traced` 与 `control` 全同。对比冻结的 `forming_safe`，241/241 天数据新鲜，但仅 230/241 天的有序 Top-5 一致：其中 7 天只换序，4 天入选名单不同（02-20、03-26、11-11、12-19）。30 股完整排名为 189/241 天一致。第一处排名差异在 02-20，第一处成交/账本差异在 03-27；策略成交实际 229 笔、预期 227 笔，总收益显示 106.51% 对 106.23%。不能用“因子近似相同”或“两条生产路径相同”代替独立参考验收。详见本轮外部目录 `daily-frozen-compare/comparison_summary.json`。
  - **数值偏差定位**：Haiku 独立复算了两条输入链路。Pandas 参考训练在 241 天的 30 股评分上重现冻结结果（误差 ≤ `5e-11`）；用生产 Polars 因果窗口、相同行序与参数重训，49/49 个 booster 的序列化文本与实际模型相同。同一窗口换用 Pandas 标准化输入后，个别模型不再逐字节一致，表明末位浮点差异可被树的分裂阈值放大。02-06 的均线平局不能解释全部 11 天；例如 02-20 所用模型训练窗口在 01-31 已结束。首笔成交分叉能追溯到前一日信号，尚未逐笔证明其后全部账本分叉，也未更改冻结预期或交易策略去追平。定位脚本见 `/private/tmp/millionaire/c3079906bc81/{ref_fit_cadence,decisive,all_models,tie_attrib}.py`。要关闭严格验收，需明确并统一数值计算口径，再独立重跑；本次不作豁免。
  - **执行改动**：新增 `quantide/strategies/example/_ml_panel.py` 将选股池周期窗口（`universe_rebalance_days`）与标准化特征面板缓存解耦，强制 `self._panel_end` 取面板真实最大日期 `panel_date_bounds(panel)[1]` 并由 `panel_covers` 守护内存与 `_PANEL_CACHE` 命中；对齐 `_ml_explanation.py` 的 `_backtest_signal_date`；新增 `test_lightgbm_1d_panel_refresh.py` 与 `test_lightgbm_1d_panel_cache.py`。
  - **独立验收**：60 项单测通过；重跑 RC1 场景 5（`traced` 与 `control_run` 完全一致），全年 241/241 个交易日 `data_cutoff == signal_date`（过期天数由 229 归零），28 个因子与冻结独立参考精度一致至 IEEE-754 末位（仅 `2024-02-06` `601318.SH` `close == MA5 == 19.87` 处存在 Polars vs Pandas `3.55e-15` 边界不等号差异）。
- **R2 `[x] 已完成`（2026-12-10 验收通过）**：
  - **执行改动**：`quantide/strategies/example/lightgbm_30m.py` `_buy_targets` 在 `self.invest_amount > 0` 时采用 `min(self.invest_amount, cash * 0.98 / empty_slots)`；`test_lightgbm_30m.py` 新增单票上限与低现金均分两条单测。
  - **独立验收**：26 项 `test_lightgbm_30m.py` 单测通过；重跑 RC1 场景 7（`traced` 与 `control_run` 完全一致），与冻结声明口径（`invest_amount=100000`）预期的 57/57 笔成交逐股/逐手/逐价/逐费完全一致，10 日收盘权益最大绝对差 `1.16e-10` 元。
- **R3 `[x] 已完成`（2026-12-10 验收通过）**：
  - **执行改动**：`_ml_intraday_labels.py` 新增 `embargo_cutoff` 与 `matured_mask`；`_ml_intraday.py` `training_rows` 与 `MinuteRankModel.fit/provenance` 支持 `embargo_bars`（默认 `0` 保持直接调用向后兼容）；`LightGBM30mStrategy` 解析 `self.embargo_bars`、扩充 `_history_bars()` 取数余量并透传至训练；同步更新 `docs/design/lightgbm_30m.md` 与 `docs/multi-interval-strategies.md`，新增 5 项单测与金标准用例。
  - **独立验收**：审阅 `git diff` 确认先剔除隔离带与无效跨周期行、再截取 `train_window_bars` 个不同成熟时隙；运行 `test_lightgbm_30m.py` 与 `test_intraday_labels.py` 共 44 项全数通过。
- **R4 `[x] 已完成`（2026-12-10 验收通过）**：
  - **执行改动**：`quantide/factors/minute_factors.py` 引入 `MINUTE_VWAP_PRICE_SCALE = 10.0`，将 `m30_vwap_dev` 的会话累计均价修正为 `cum_amount * 10.0 / cum_volume`，并在因子元数据与文档字符串写明 `amount`（千元）/ `volume`（手）存储契约；`tests/ground_truth/datasets/test_minute_factors.py` 对齐合成数据单位并新增 RC1 实测样例金标准单测。
  - **独立验收**：相关因子、插件发现、30m 策略及消融单测共 87 项全部通过；在 RC1 `controlled` 全量 28,800 条 30m 行情上实测 `m30_vwap_dev` 均值 `-9.95e-06`、区间 `[-0.00560, +0.00589]`（修复前为 `8.96～9.04`）；`ruff`/`flake8`/`mypy` 零告警。
- **R2–R4 联合续验（场景 7）**：旧冻结 `declared` 只修正预算，仍用旧 VWAP 单位，且允许 `exit_ts == T`，不能直接用它认证 R3/R4 后的输出。本轮保留冻结文件，用独立 Pandas 参考另算一份：均价改为 `cum_amount × 10 / cum_volume`，`embargo_bars=1` 时要求 `exit_ts < T`，其余参数不变。工作树真实回测与无追踪对照一致；与这份独立参考比较，80/80 槽的完整排名一致、57/57 笔策略成交的时间/标的/方向/股数/价款/费用一致（金额容差 `1e-7` 元），10 天日终权益最大绝对差为 0。另有 83 项分钟策略、因子、归因与时间对齐测试通过（0 skip/xfail）。证据见本轮目录 `ref30/derivation.json` 和 `actual/7-LightGBM30mStrategy/reference_comparison.json`。
- **R5 `[x] 已完成`（2026-12-10 验收通过）**：
  - **执行改动**：新增 `quantide/strategies/example/_ml_observability.py`（并纳入 `_pipeline_version()`），在 `_ml_support.py`、`_ml_rank.py`、`lightgbm_1d.py` 中记录并持久化 `train_start`、`matured_train_end`、`exit_end`、`panel_cutoff`、`fitted_rows`、`fitted_assets`（存入 `ModelArtifact.extra`、重载恢复、经 `strategy.provenance()` 与 `strategy._decision["provenance"]` 暴露，同时保持 `ModelArtifact.train_end`、`_fit_ml_model` 签名与 `_save_model_artifact` 子类签名向后兼容）；在 `strategy._decision["full_ranking"]` 暴露完整截面排序与得分；新增 `tests/unit/quantide/strategies/example/test_lightgbm_1d_provenance.py`。
  - **本轮真实回测复核**：241/241 条日频决策均带完整 30 股排名，49 次重训的 `train_start`、`matured_train_end`、`exit_end`、`panel_cutoff`、`fitted_rows`、`fitted_assets` 逐次对齐冻结 `forming_safe/training.csv`（每次 600 行、30 股）。这只证明训练窗口与可观测性，不代表 R1 的逐日排名已经对齐。
  - **独立验收**：`test_lightgbm_1d*.py` 与 `test_strategy_signal_retry.py` 共 69 项单测全部通过（实测 `horizon=3, train_window=20` 精确输出 `train_start`/`matured_train_end`/`exit_end`/`panel_cutoff`/`fitted_rows`/`fitted_assets` 及重载一致性，完整截面排名与 `targets` 一致）；各源码文件均 `< 980` 行，`ruff`/`flake8`/`mypy` 全绿。
- **R6 `[x]` 日频引擎**：请求 LightGBM 时缺依赖报错；不足 30 行的成熟样本不会触发岭回归，决策等待数据、保留持仓。生产加载也拒绝已保存的 `Prior-Ridge`；显式禁用 LightGBM 的内部离线对照仍可拟合和重载岭回归。新增回归覆盖侧录决策、在线训练和模型重载。另将训练溯源交接改为上下文隔离，防止并发实例消费对方的行数/日期。
- **R7 `[x]` 月频门槛**：只让达到闭合月数的标的进入训练和当月候选，标签显式按决策日截断；未拟合 booster 不发新意图、不延后下次重训。独立模型的少样本排序按首特征打分。修复及原有月频/标签用例共 50 项通过；真实场景 6 与无追踪对照一致，冻结参考的 11 次完整排名、91 笔策略成交均吻合，5 笔框架清仓单列，241 天权益最大绝对差 `4.66e-10` 元，五项绩效指标展示值一致。见 `final-ml/actual/6-LightGBM1MStrategy/reference_comparison.json`。
- **R8 `[x]` 期末清仓**：`docs/backtesting.md` 新增「最后一个交易日：清仓还是估值？」。核对 `stop_backtest`、撮合与 `mark_session_close`，并验证可卖、部分/全部 T+1 锁定、缺报价、拒卖与分钟量不足；`mkdocs build --strict` 在本轮外部目录通过。

## 5. 本轮验证范围

- 跨层联合回归 `review-regression.xml`：468 项通过，0 skip/xfail。含三种运行模式的 AC6001 用例；更新了三个测试替身，显式断言生产传入默认 `embargo_bars=1`，未放宽成交断言。
- 完整生产质量、全量 MyPy、严格文档构建、工作树布局均通过。全量单测也运行了一遍，但与修复并行，结果为 **8329 passed / 22 failed / 2 skipped，覆盖率 84.15%**。这不是最终版本的绿色全量门禁。将这 22 个用例在稳定源码上逐一重跑，12 项通过，10 项仍失败：已安装 CLI 启动端口 1 项、配置/升级/注册表锁文件 7 项、策略资格页面 2 项（缺 `_detail_qualification_card`）。另有 2 项跳过原因为当前上下文无法导入 `GatewayBroker`。这 10 项不在本报告的八个策略/文档修复项中，未标为通过。详见本轮 `unit.xml`、`recheck.xml`；未做发布或三平台认证。
