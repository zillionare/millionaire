# 策略风洞

策略风洞把“AI 可以任意实现，只要通过确定性检验”的方法论用到策略上。内置策略与用户（或 AI）编写的策略走同一套检查，没有豁免。

## 五项检查

| 检查 | 内容 | 复用 |
| --- | --- | --- |
| **S1 契约与静态检查** | 声明完整（`STRATEGY_ID`/`VERSION`/`DISPLAY_NAME`/`BAR_INTERVAL`/`PARAMS`/`REQUIRED_DATASETS`）；无网络、无系统时间、无越权文件读写、无直接存储访问；不使用 forming bar | 因子风洞静态检查 |
| **S2 冒烟回测** | 在样本区间上无异常跑完；**零成交判 `INCONCLUSIVE`** | 回测引擎 |
| **S3 未来截断扰动** | 改动截断点之后的数据，截断点之前的信号与订单不变 | v0.4-001 `audit/future.py`、`mutations.py`、`cutoffs.py` |
| **S4 账户守恒与交易规则** | 现金与持仓守恒；**成交时点超出可卖数量的卖单即 `FAIL`**；涨跌停、停牌不可成交意图如实记录 | v0.4-001 `audit/account.py` |
| **S5 确定性** | 相同数据、参数、种子两次运行结果一致 | — |

S2–S5 由真实回测引擎执行（`quantide/service/strategy_engine.py`）：在隔离子进程里用随仓库提交的样本集装配离线市场，驱动 `BacktestRunner`/`BacktestBroker`。S4 通过注入的 `RecordingBacktestBroker` 子类记录 Broker 在**成交时点**拒绝的卖单——被拒本身就是失败证据，不允许“靠 Broker 拒单兜底”。指纹纳入样本集内容哈希，改样本即 `STALE`。

## 判定

| 状态 | 含义 |
| --- | --- |
| `PASS` | 全部必需检查通过，且当前指纹匹配 |
| `FAIL` | 任一必需检查失败（含截断点前信号变化、成交时点超卖） |
| `INCONCLUSIVE` | 零成交、数据或执行器不足、预算超限 |
| `STALE` | 源码、参数、因子清单、标签、对齐规则、预设或区间变化，旧结论失效 |
| `UNVERIFIED` | 从未对该预设与区间检查 |

## 仿真硬门禁

**任何策略进入仿真都必须是当前指纹 `PASS`。** `FAIL`、`INCONCLUSIVE`、`STALE`、`UNVERIFIED` 一律拒绝，并给出“先跑 `millionaire strategy check`”的入口。

这比因子风洞对普通因子的门禁（只阻断 `FAIL`）更严格，两者有意不同：

- 因子可以带着 `INCONCLUSIVE` 进入研究，只是不能当作已通过；
- 策略一旦进入仿真就会产生真实（或仿真）委托，因此必须证据充分。

回测可以在非 `PASS` 状态下运行，但报告页必须显著标注徽章，不能用“回测能跑”暗示策略已验证。

## 指纹

```text
fingerprint = sha256(canonical_json({
    source_hash, params_hash, required_datasets, data_hash, checker_version,
    feature_ids, feature_intervals, label_spec, alignment_rules,
    preset_id, start, end
}))
```

换因子、换标签、换跨周期对齐、换预设或换回测区间，都会让旧 `PASS` 失效。同一策略在两个预设或两个区间上各有独立徽章，不能互相顶替。

## 防硬编码

S1 静态扫描拒绝以下源码模式：

- 网络访问（`requests`、`httpx`、`urllib`）；
- 读取系统时间（`datetime.now(`、`time.time(`）；
- `include_forming_bar=True`；
- 直接打开本地绝对路径。

## 命令

```bash
millionaire strategy check my_breakout --preset p1 --start 2024-01-01 --end 2024-12-31 --json
```

退出码：`0` `PASS`；`2` 参数或声明错误；`3` `FAIL`；`4` `INCONCLUSIVE`/`STALE`/`UNVERIFIED`。

## 相关

- [多周期机器学习策略](multi-interval-strategies.md)
- [策略与因子审计](strategy-audit.md)
- [因子风洞机制](wind-tunnel.md)
- [成交时序与策略防呆](execution.md)
