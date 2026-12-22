# 策略风洞

策略风洞把“AI 可以任意实现，只要通过确定性检验”的方法论用到策略上。内置策略与用户（或 AI）编写的策略走同一套检查，没有豁免。

## 实现资格（Qualification）与执行门禁是两道独立门

风洞产出两种结论，绝不互相顶替：

- **实现资格**：只回答“这个策略实现、以及它引用的外部自定义因子源码，是否可信”。它只签入 **S1–S5 对应的实现身份**——`STRATEGY_ID`/`VERSION`/周期/必需数据集、用户策略整份源码哈希（R-01）与外部自定义因子的身份/源码哈希；**普通参数、日期、本金、佣金/滑点、数据刷新与预设名都不参与**，它们保留为该次运行证据。发布/CI 认证的官方内置策略且只用内置因子时，直接显示为发布认证，无需本地重跑；官方内置策略一旦叠加外部自定义因子，仍必须取得当前 `PASS`。外部因子源码改动、已有 `FAIL`、无法解析的自定义因子或无法确认的来源一律失败关闭，同名或派生类不能冒充内置策略，也没有全局绕过。
- **执行门禁**：回答“这次具体回测能否转入仿真”。它由**实现资格 + 合法性**组成：已完成回测、成交模型与仿真对齐、数据就绪、权限与持久化来源/配置完整；它**不要求**该次回测在当前本地行情上重新取得 `PASS`。数据就绪预检属于执行侧，不是“资格”。

```bash
# 只看实现资格（身份检查，不读行情、不替代执行门禁）
millionaire strategy qualify LightGBM1DStrategy --json
```

## 五项检查

| 检查 | 内容 | 复用 |
| --- | --- | --- |
| **S1 契约与静态检查** | 声明完整（`STRATEGY_ID`/`VERSION`/`DISPLAY_NAME`/`BAR_INTERVAL`/`REQUIRED_DATASETS`，`PARAMS` 可选若提供 `default_config()`）且源文件可解析；无网络、无系统时间、无越权文件读写、无直接存储访问；不使用 forming bar | `strategy_wind_tunnel` S1 静态扫描 |
| **S2 冒烟回测** | 在样本区间上无异常跑完；**零成交判 `INCONCLUSIVE`** | 回测引擎 |
| **S3 未来截断扰动** | 改动截断点之后的数据，截断点之前的信号与订单不变 | `audit/cutoffs.py` + `strategy_market` |
| **S4 账户守恒与交易规则** | 现金与持仓守恒；**成交时点超出可卖数量的卖单即 `FAIL`**；涨跌停、停牌不可成交意图如实记录 | `RecordingBacktestBroker` 与现金守恒核对 |
| **S5 确定性** | 相同数据、参数、种子两次运行结果一致 | — |

S2–S5 由真实回测引擎执行（`quantide/service/strategy_engine.py`）：在隔离子进程里驱动 `BacktestRunner`/`BacktestBroker`。S4 通过注入的 `RecordingBacktestBroker` 子类记录 Broker 在**成交时点**拒绝的卖单——被拒本身就是失败证据，不允许“靠 Broker 拒单兜底”。

检查分两种证据来源，绝不互相顶替：

- **本地行情重检（`1d`）**：`--start/--end` 会先读取并签名本地日线（决策窗口逐日完整；严格校验策略或有效 `config` 声明的预热期交易日数，如 `WARMUP_SESSIONS`、`train_window + 35` 等，不足或 0 日均直接拒检而非截短预热，规则策略无 80 日硬下限），保留全生命周期（`list_date`/`delist_date`）与停牌资产，把同一份不可变帧物化到临时目录（含 `suspensions` 与针对 `index_pit` 必需且校验 200 日新鲜度的 PIT `index_weight` 切片），子进程复算签名后才回放。报告带 `local-daily:` 内容哈希，是唯一能清除仿真门禁的证据。
- **本地行情重检（`30m`）**：读取同一窗口的已收盘 30 分钟 bar（10:00/10:30/11:00/11:30/13:30/14:00/14:30/15:00），并同时签名成交读取的日线复权/涨跌停/ST 参考帧、停牌与 PIT `index_weight` 切片及声明的 30m 预热期。系统按每只证券各自**已上市且非停牌**的时段/槽位严格校验完整性（停牌、窗口内新上市与退市资产保留进入自动池以消除幸存者偏差，对非闭合或 NaN/无穷大或非停牌缺口直接拒绝）；当前本地交易日最多接受到已过的最近闭合槽位，不会只凭标准标签认定未来 bar 已收盘。扰动按 bar 级 cutoff 截断，报告带 `local-30m:` 内容哈希。
- **本地行情重检（`1M`）**：按策略声明的 `HISTORY_TRADING_DAYS` 签名真实日线预热、回测窗口、全生命周期/停牌状态、PIT `index_weight` 切片和完整交易日历，并包含回测结束月之后的下月首个实际交易日，使月末意图的 09:30 开盘执行时点可验证。S1–S5 在隔离子进程用真实 `FrameType.MONTH` 回放；S3 的 cutoff 取实际月末交易日，只比较截断前已产生的月末意图，不让未来月份、未来日线或截面标签进入特征。回测区间结束时仍有未执行的 `next_open` 月度意图，或预热不足、残月、辅助字段/涨跌停/复权缺失、非有限值时，门禁保持 `INCONCLUSIVE`，不填充价格、不缩短预热。报告带 `local-monthly:` 内容哈希。当前只对共享月度意图执行路径的 `MonthlyMAStrategy`/`LightGBM1MStrategy` 放行。
- **离线样本**：省略区间时使用随仓库提交的样本集，结果标记 `evidence: offline_sample`，`paper_eligible` 恒为 `false`；样本 `PASS` 不能授权实际行情。

指纹纳入样本集或本地行情的内容哈希，改一条 bar 即 `STALE`；`local-daily:`、`local-30m:`、`local-monthly:` 三种证据互不授权。

## 判定

| 状态 | 含义 |
| --- | --- |
| `PASS` | 全部必需检查通过，且当前指纹匹配 |
| `FAIL` | 任一必需检查失败（含截断点前信号变化、成交时点超卖） |
| `INCONCLUSIVE` | 零成交、数据或执行器不足、预算超限 |
| `STALE` | 源码、参数、因子清单、标签、对齐规则、预设或区间变化，旧结论失效 |
| `UNVERIFIED` | 从未对该预设与区间检查 |

## 仿真硬门禁

**转入仿真与重启恢复由“实现资格 + 合法性”决定，而不是要求该次回测在当前本地行情上重新取得 `PASS`。** 具体分两类：

- **官方内置策略且只用内置因子**：发布/CI 认证即放行。即使本地从未跑过任何风洞、也没有对应报告，一个合法且已完成（`finished`）的回测可以直接转入仿真并在重启后恢复。
- **用户策略，或官方内置但叠加了外部自定义因子**：需要一次与结构身份匹配的 S1–S5 `PASS`（`millionaire strategy check` 或 Web 重检记录）。此后**更换合法区间、本金、手续费/滑点、普通参数或刷新行情，都不需要重新运行 `strategy check`**；只有改动策略源码、`VERSION`、必需数据集或外部因子源码，才会让结构身份变化并拒绝。

独立保留的门禁（与 S1–S5 报告无关）：回测必须已完成、策略可解析、成交模型与仿真对齐（`next_open` 等）、数据就绪、权限与持久化来源/配置完整、重启安全。部署时把结构身份写入运行快照；重启时，**官方内置且只用内置因子的策略按发布认证直接放行**——程序升级导致版本号变化，或旧版本记录缺少核验信息，都不会阻断它（这是“策略验证”层面的放行，与“回测”看收益无关；升级后自带策略表现可能变化，建议用户重新跑一次回测确认，但不阻断仿真）。用户策略或叠加了外部自定义因子的策略仍按快照严格复核：快照身份须与已存 `gate_fingerprint` 及解析出的策略一致，内容变化时须重新做一次策略验证。两类策略在恢复时都再次执行与部署相同的成交模型合法性校验，**不要求对应的 S1–S5 报告**；因此部署拒绝的非法成交模型在恢复时同样拒绝，合法参数改动两端都不需重跑。

这比因子风洞对普通因子的门禁（只阻断 `FAIL`）更严格，两者有意不同：

- 因子可以带着 `INCONCLUSIVE` 进入研究，只是不能当作已通过；
- 策略一旦进入仿真就会产生真实（或仿真）委托，因此必须证据充分。

回测可以在非 `PASS` 状态下运行，但报告页必须显著标注徽章，不能用“回测能跑”暗示策略已验证。部署与重启的放行只看实现资格与合法性，不因为该次回测缺少本地 `PASS` 而拒绝。

## 指纹

```text
fingerprint = sha256(canonical_json({
    source_hash, params, version, bar_interval, required_datasets,
    feature_ids, feature_intervals, feature_source_hashes,
    label_spec, alignment_rules, execution_spec,
    preset_id, start, end, data_hash, checker_version, framework_version
}))
```

其中 `source_hash` 跟踪用户策略源文件及其 AST 导入的用户目录模块（含相对导入、用户包及多模块 `import`），`feature_source_hashes` 跟踪用到的外部插件因子源码；`quantide/` 框架源码本身不进指纹，而 `framework_version` 随版本升级变化（升级后旧 `PASS` 自动降级为 `STALE`）。换因子、换标签、换跨周期对齐（如 `alignment_rule`）、换预设或换回测区间，都会让旧 `PASS` 失效。同一策略在两个预设或两个区间上各有独立徽章，不能互相顶替。`strategy_reports.json` 对每个策略的 `by_fingerprint` 保留最近 32 条指纹，裁剪时会保护已部署/运行态正在使用的指纹；若运行态指纹枚举失败（非可选组件缺失）、已存在的 `strategy_runtimes.json` 无法读取/解析，或其中参与保护集合的已知字段（`strategy_runtimes`/`runtime_specs`/`backtest_history` 及其元素、`gate_snapshot`）结构不合法，本次不裁剪、保留全部已存指纹并记录警告（不回显文件内容、不改写该文件），避免把仍在使用的报告误删；状态文件修复后按有效保护集合恢复裁剪；服务重启时会按当前代码、配置、插件与版本号快速重算指纹并与持久化的记录对比：系统自带且只用内置因子的策略即使版本升级或旧规格缺少记录也会自动恢复运行；自己开发的策略或带自定义因子的策略，内容变化、版本升级或记录缺失时会显示为「已暂停」，需要重新做一次策略验证后再继续（不会静默消失，可在「交易(仿真)」页或运行时监控看到原因并重新启动）。

该运行指纹之外，每份报告另记 `qualification_fingerprint`：只含策略实现身份与外部自定义因子源码（见上文“实现资格”），普通参数、区间、本金、费用/滑点、预设与行情签名都不进入。于是调整参数或刷新行情只让执行门禁 `STALE`，不会误伤实现资格；反之改策略源码或外部因子源码会同时让两者失效。

## 防硬编码

S1 静态扫描拒绝以下源码模式：

- 网络访问（`requests`、`httpx`、`urllib`）；
- 读取系统时间（`datetime.now(`、`time.time(`）；
- `include_forming_bar=True`；
- 直接打开本地绝对路径。

## 命令

```bash
# 按已完成回测 ID 重检（读取服务端持久化的实际策略配置、预设、区间与本金）
millionaire strategy check --backtest <portfolio_id> --json

# 或按策略类与显式区间重检（不可与 --backtest 混用）
millionaire strategy check RuleRotationStrategy --start 2024-06-03 --end 2024-08-30 --json

# 回测选了因子组合时，必须带同一个 --preset（示例或已保存的组合 ID）
millionaire strategy check LightGBM1DStrategy --preset example:ml_stock_selection_daily \
  --start 2024-11-01 --end 2024-11-29 --json
```

也可在 Web **策略 → 策略列表 → 风洞验证** 列点击「验证」或「重新验证」，选择已完成的回测并点击「开始验证」。
列表显示默认配置的验证状态。已验证的策略只显示状态，不提供重复验证按钮。使用不同自定义因子的回测可从报告返回策略列表，验证对应组合。没有可选记录时请先运行回测。

由后台单飞作业按该次回测的实际持久化配置执行隔离 S1–S5 重检并记录结构身份（只生成报告，不自动启动仿真；30m 报告上同时出现的 D-42 30m/日线一致性黄色 `WARN` 徽章是非阻塞提示，不影响部署放行）。

退出码：`0` `PASS`；`2` 参数或声明错误；`3` `FAIL`；`4` `INCONCLUSIVE`/`STALE`/`UNVERIFIED`。

`millionaire strategy qualify <策略名> [--preset <组合 ID>] --json` 只输出实现资格，退出码 `0` 表示已认证（含官方内置的发布认证），`4` 表示未认证/已过期/身份未确认；它与 `check` 共用策略名与预设参数，但**不读行情、不替代执行门禁**。`strategy list` 同时给出每个策略的 `qualification`/`qualified`/`qualification_source` 与执行门禁状态。

重检读取的是同一份 `get_data_home()` 本地行情与同一份应用配置目录：CLI 与 Web
必须指向同一个数据目录，`PASS` 才会落在 Web 读取的
`<config home>/strategies/strategy_reports.json`。

### 身份边界

实现资格与部署放行比对的是**结构身份**，而不是“大致相同”的整次运行身份：

- 进入资格的结构身份：`STRATEGY_ID`、`VERSION`、周期、必需数据集、用户策略源码哈希、
  外部自定义因子的身份/源码哈希。任一项变化都会让资格 `STALE`/`UNVERIFIED` 并拒绝部署与恢复。
- **不进入资格**：决策参数（`features`、`label_kind`、`horizon`、`invest` 等）、成交口径与滑点、
  费用与资金、风控程序、预设 ID、回测起止日期与本地行情内容签名。它们保留为该次运行证据，
  改动后**无需**重新运行 `strategy check` 即可部署。
- `benchmark` 与 `save_logs` 等纯展示/日志字段不参与决策、撮合或账本重放。
- `1d` 仿真支持显式 `next_open` 或 `cheat_on_close`。日线 `cheat_on_close` 要求运行时有实时行情，并在收盘前 n 分钟提交。`30m` 仍按下一根 bar 开盘执行，只有内置 `LightGBM30mStrategy` 的受信收盘入口例外。`1M` 仍按下月首个交易日开盘执行。未显式声明成交模式的回测会在门禁侧拒绝。这属于成交模型合法性，与 S1–S5 报告无关。

## 相关

- [多周期机器学习策略](multi-interval-strategies.md)
- [策略与因子审计](strategy-audit.md)
- [因子风洞机制](wind-tunnel.md)
- [成交时序与策略防呆](execution.md)
