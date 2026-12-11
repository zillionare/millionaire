# 内置策略数值回归

## 发布前怎么跑

在待发布的**干净源码检出**中，使用项目 Python 3.13 环境，安装测试依赖和 `ml30m` extra。从仓库根目录执行：

```sh
python -B -m scripts.artifact_paths --run python -I -B tests/certification/check_strategies.py
```

默认检查七个策略。双均线运行已有历史黄金回测，不建立第二份答案。其余六个策略各自解包同一个 `controlled` 行情快照，先用**不导入生产策略的独立程序**重建预期并核对 SHA-256，再用真实 `BacktestRunner`、策略和经纪商回放，与 Git 中的正式答案比较。任何一步失败即非零退出；以最后一个通过的场景代替整批通过是不正确的。

| 策略 | `--scenario` | 固定场景核对重点 |
|---|---|---|
| `DualMAStrategy` | `dual_ma` | 使用 `tests/e2e/backtest/test_dual_ma_accuracy.py` 和 `tests/assets/baselines/dual_ma_2024.backtest.json`；保留原有历史行情、预热和成交口径。 |
| `MonthlyMAStrategy` | `monthly_ma` | 165 天；完整月的 3/12 均线，非月末不决策，月末意图在下月首个交易日开盘执行。 |
| `RuleRotationStrategy` | `rule_rotation` | 36 个交易日；固定池的 20 日动量前两名、T+1 可卖量、进出组合意图和末日清仓。 |
| `Rule30mStrategy` | `rule_30m` | 36 日 × 8 个闭合槽位；4/12 均线交叉、放量过滤、未下单槽位和下一槽开盘成交。 |
| `LightGBM1MStrategy` | `lightgbm_1m` | 241 日；11 个真实月末的完整排名、标签成熟窗口、91 笔策略成交，期末 5 笔框架清仓另列。 |
| `LightGBM30mStrategy` | `lightgbm_30m` | 10 日 × 8 槽；前一已收盘日线、VWAP 千元/手换算、训练隔离带一槽、按 480 个成熟槽位取窗口、单票预算上限和 57 笔策略成交。 |
| `LightGBM1DStrategy` | `lightgbm_1d` | 241 天完整截面、49 次重训、229 笔策略成交及 4 笔末日清仓。保留 `check_daily.py` 作为单策略兼容入口。 |

只检查受影响策略时，可重复指定 `--scenario`。默认的 `--mode all` 做两条检查；`oracle` 只独立重建冻结文件，`replay` 只用冻结文件检查生产回放。双均线只有已有的黄金回放，不提供 `oracle` 重建模式。

```sh
# 修改月末调度：两个月频策略均需核对
python -B -m scripts.artifact_paths --run python -I -B tests/certification/check_strategies.py --scenario monthly_ma --scenario lightgbm_1m
# 改动交易日历、撮合、费用或日终估值：运行上面的七策略完整命令
```

## 材料放在哪里

- **行情和上游配方**：`tests/assets/strategy_certification/ce-strategy-input-v1-rc1.zip`、`SHA256SUMS`、`build-rc1.py.txt`。ZIP 内清单记载上游 Git 文件、单位和逐表摘要。`controlled` 为合成行情，不能用来证明投资收益；不要混入 `observed`。
- **权威预期**：六个 `controlled` 策略各在 `tests/assets/strategy_certification/<scenario>/` 有一个 `manifest.json`，绑定场景、日期、输入和预期文件哈希、数值库版本。`decisions.csv` 保存含无动作日/槽的信号或排名，`orders_fills.csv` 保存策略成交，`framework_liquidation.csv` 单列期末清仓（没有则只含表头），`daily_ledger.csv` 是逐日账本，`summary.json` 为清仓后期末数值和指标；ML 场景另有 `training.csv`。双均线使用上表的原有公开基准。材料索引见仓库的 `tests/assets/strategy_certification/README.md`。
- **独立参考与实际侧**：`tests/certification/` 中的参考程序只读行情，不从实际决策、模型文件或生产账本反推预期。生产观测器保留真实的策略、数据与撮合路径。日志、SQLite、解包行情、独立复算结果和 `actual.json` 写入命令打印的外部本次运行目录，不入 Git。安装 wheel 不包含这些开发夹具。

## 回归失败时

1. 先区分**哈希失败**和**行为失败**。原行情或正式预期自检失败，就先检查检出版本；若是独立重建结果字节不同，核对清单里的库版本、单线程配置和第一处差异，不要重写预期。
2. 行为失败按时间定位：先看是否漏日/漏槽、排名及意图，再看可执行时点、T+1、整手、成交价量费，最后对齐现金、持仓和指标。末日盘中账本与框架清仓后净值不是同一时点，不得直接相减判错。
3. 如果是生产缺陷，修生产代码并加可手算的小测试，再跑受影响场景。如果是合同有意改变或独立参考有错，先用独立证据说明原因，另行审阅参考源码和基准差异；新版本成为唯一入口。**禁止把生产输出直接当预期或为通过而放宽容差。**
4. 在干净检出记录提交、命令和结果。完整认证按需执行，不自动加入日常 pytest 或 CI。日常边界测试（如 `test_monthly_bars.py`、`test_lightgbm_1m_history_gate.py`、`test_intraday_labels.py`）继续保留；数值场景通过不替代[完整版本发布门禁](quality.md)，也不声称覆盖停牌、真实市场或三平台安装。
