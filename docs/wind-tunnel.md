# 因子风洞机制（Wind Tunnel）

量化研究中最隐蔽的风险不是模型不够复杂，而是因子里混入了**未来函数（Look-ahead Bias）**、**跨证券串行污染**、**预热期脏值**或**非确定性计算**——它们会让回测净值虚高，却在仿真和实盘中彻底失效。

Millionaire 提供确定性的**因子风洞机制（Wind Tunnel）**。无论是系统内置因子、用户在 `factor_dir` 编写的外部因子插件，还是通过 Web `/factors/studio`（默认打开 AI 因子工坊，同页也可切换到数据源或策略工坊）由 AI 生成的因子，都使用同一套风洞引擎做正确性体检、截面共线性查重与四重指纹追踪。

## 如何触发风洞

风洞在三个入口共享同一套后端实现：

1. **Web 因子详情页**：进入 `/factors/<factor_id>`，查看当前风洞徽章、逐项检查结果、首次差异（First Difference）与正交性摘要，支持运行体检或导出 JSON / Markdown 证据报告。
2. **Web AI 因子工坊**：在 `/factors/studio` 中，AI 调用 `write_factor_plugin` 落盘后会先执行受控子进程**烟雾预检（Smoke Check）**，通过后再调用 `run_factor_wind_tunnel` 执行完整风洞；只有当前指纹取得 `PASS`，AI 才能继续生成 IC 结论或保存因子组合。
3. **命令行（CLI）**：

```bash
millionaire factor check <factor_id或.py路径> --json
```

CLI 退出码是固定契约：`0` 为 `PASS`，`2` 为参数或插件契约错误，`3` 为风洞 `FAIL`，`4` 为 `INCONCLUSIVE`/`STALE`/`UNVERIFIED`/`INSUFFICIENT_DATA`（证据或样本不足）。

## 五项核心正确性检查

对外部因子插件（`FACTOR_PLUGIN`），风洞在受控子进程中依次执行以下 5 项检查：

| 检查项 ID | 必检 | 拦截目标与判定规则 |
| --- | --- | --- |
| `plugin.contract` | 是 | **输入/输出契约与数值合法性**：校验输入包含声明的 `required_columns`、`asset` 和时间列（日线为 `date`，30 分钟与月线为 `dt`），且按 `(asset, <时间列>)` 升序无重复键；校验输出与输入行数及主键严格对齐；拒绝任何 `NaN` 或 `±Inf`（缺失值与除零必须转为 `null`）；**预热期强校验**：若声明 `warmup_bars = W`，每只证券前 `W` 行（下标 `0 .. W-1`）必须严格为 `null`，出现任何非空值立即判 `FAIL`（`warmup_violation`）；若全样本无任何有效有限值，判 `INCONCLUSIVE`。 |
| `plugin.cross_section_isolation` | 是 | **跨证券隔离（防漏写 `.over("asset")`）**：对 `scope="time_series"` 的时序因子，先在全市场多只证券面板上计算目标证券序列，再单独抽取该证券子集独立计算。只要两次摘要不一致（例如 `shift`、`rolling`、`pct_change` 漏写 `.over("asset")` 导致前一只股票尾部串入后一只股票头部），立即判 `FAIL` 并返回首次差异日期与数值（`cross_sectional_dependency`）。截面因子（`scope="cross_sectional"`）此项标为 `NOT_APPLICABLE`。 |
| `plugin.deterministic` | 是 | **确定性重放**：在同一输入面板上连续独立运行两次，比对输出的规范化哈希（Canonical Digest）。若因子内部依赖未固定种子的随机数、当前系统时间或无序集合遍历导致两次结果不同，判 `FAIL`。 |
| `plugin.future_invariance` | 是 | **多截断点、多模式、冷/热双分支未来扰动**：在样本区间内部自动选取 3 个时间截断点（不足 3 个判 `INCONCLUSIVE`）。在每个截断点 $t_k$，保持 $\le t_k$ 的历史输入不变，将 $> t_k$ 的未来行情分别篡改为 `zero`（归零）、`extreme`（极端放大）和 `random`（固定种子随机扰动），要求截断点之前的因子输出逐位不变：<br>• **冷分支（Cold）**：每次在全新子进程中计算扰动面板，拦截 `shift(-n)`、`reverse`、全样本均值/分位数等未来数据读取；<br>• **热分支（Warm）**：在同一子进程内先用完整未扰动数据预热模块，再立即计算未来扰动数据，拦截利用模块级全局变量/字典缓存未来统计量的隐蔽泄漏。<br>同时强制核对“未来行确实被修改”且“截断点前存在有效非空输出”，防止空结果蒙混过关。 |
| `plugin.golden_cases` | 选填 | **手算黄金样本对拍**：在 `FACTOR_PLUGIN = FactorPlugin(..., golden_cases=tuple(GOLDEN_CASES))` 中显式传入 `GoldenCase(name, bars, expected, atol=1e-9)` 后（仅定义模块级 `GOLDEN_CASES` 变量而未传入插件会被忽略），风洞会构造微型输入逐行核对实际输出、空值位置与手算期望值；未传入插件时标为 `NOT_APPLICABLE`，一旦传入则任何偏差均判 `FAIL`。 |

对于系统内置因子，风洞对应运行 `factor.schema`、`factor.metadata`、`factor.deterministic` 与 `factor.future_invariance` 四项检查。

## 截面正交性与共线性查重

当正确性检查取得 `PASS` 后，风洞自动计算该因子与当前因子库（内置因子 + 同周期已注册外部因子）的**逐日截面 Spearman 秩相关系数均值**：

- **`max_abs_rank_corr` 与 `nearest_peer_id`**：给出与现有因子库的最大绝对秩相关及最相似因子 ID。
- **高共线性预警（`high_collinearity`）**：当 `|corr| >= 0.85` 时标记高共线性，提示该因子与既有因子高度冗余。
- **`top_peers` 明细**：列出相关性最高的前序存量因子、所属分组、平均秩相关系数与共同有效交易日数。
- **周期与复权口径对齐**：日线（`1d`）、30 分钟（`30m`）和月线（`1M`）各自与同周期因子比较。月线正交性从同一份原始日线出发，按候选因子与对手因子各自声明的 `price_adjustment`（`hfq` 后复权或 `raw` 原始价）独立聚合闭合自然月，并自动剔除月末未闭合残月；若交易日历无法判定月末是否闭合，安全降级为 `INCONCLUSIVE`。

## 受控子进程沙盒与资源预算

外部因子代码不在 Web 主服务进程内直接裸跑，所有插件发现、写入烟雾预检与风洞计算均通过 `spawn` 独立子进程执行：

- **进程组与作业隔离**：POSIX 下创建独立会话进程组（`setsid`），超时或用户点击“停止”时连同全部后代进程一并终止；Windows 下绑定 `JobObject (KILL_ON_JOB_CLOSE)`。
- **时间与内存上限**：单次插件导入或计算默认限时 15 秒（可用 `QUANTIDE_FACTOR_PLUGIN_TIMEOUT` 调整）。AI 工坊的因子风洞整体限时 300 秒，包含行情加载、冷/热扰动和相关性查重。单个插件子进程的内存上限默认是 4096 MiB，按需使用，不会提前占用全部额度。
- **如何调整**：在「系统维护 → 系统设置 → 因子插件预算」中设置 256–65536 MiB。保存后，新启动的插件进程会使用这一设置；有效的 `QUANTIDE_FACTOR_PLUGIN_MEMORY_MB` 环境变量优先。请给操作系统和后台服务留出内存。若遇到内存不足，工坊卡片提供设置链接；若是时间不足，调高内存不一定有用。
- **输入与结论**：在 `required_columns` 中声明插件读取的所有非键列，包括调用方提供的扩展字段。键列始终保留，`hfq` 只复权一次，`raw` 保留 `adjust`。预算不足表示没有完成检查，不代表因子有误，也不代表通过。风洞通过后才查重，未计算的相关性不等于零。
- **源码字节校验**：按源码字节流 SHA-256 编译加载，绝不复用旁边可能过期的 `.pyc` 缓存。

## 五态风洞徽章与指纹失效（Stale Detection）

每次风洞完成后，系统会持久化完整报告（账本 `wind-tunnel-records.json` 损坏时 fail-closed 报错而不静默回退为空）并记录四重指纹：**源码指纹（`source_hash`）**、**配置指纹（`config_hash`）**、**行情数据指纹（`data_hash` / `data_signature`）**与**审计规则版本（`oracle_version`）**。因子在界面与 CLI 中呈现五种状态：

1. **`UNVERIFIED`（未检验）**：尚未运行过风洞。
2. **`PASS`（通过）**：全部必检项通过，且当前源码、配置、审计规则版本与被检窗口数据指纹一致；其中 `data_signature` 监听 `data_home` 下本地数据变化，变化时触发重新加载被检区间 `[data_start, data_end]` 的行情帧（及月线 `calendar`）重算 `data_hash`。
3. **`FAIL`（未通过）**：任一必检项失败，附带精确到时间、证券、字段、期望值与实际值的 `first_difference`。
4. **`INCONCLUSIVE`（证据不足）**：未发现确定性违例，但样本窗口不足 3 个截断点、输出全空或缺少日历证据，不能当作通过。
5. **`STALE`（已过期）**：曾经体检过，但之后**修改了因子代码、同步了改变被检窗口行情的数据或变更了风洞参数**，原有结论自动失效并降级为 `STALE`，必须重跑风洞。

## 下游门禁与回测实验事实冻结

- **研究与因子组合门禁**：普通自定义因子研究、每日跟踪和因子组合加载会拦截 `FAIL` 因子；Web AI 因子工坊要求更严格，只有当前指纹为 `PASS` 才允许运行 IC 研究、保存因子组合或发起消融回测。账本无法读取时门禁保持失败即拒绝，绝不把“状态未知”当作通过。
- **纯展示降级**：因子选择器（回测向导、因子组合弹窗）只展示徽章，不据此放行执行。账本读取或解析失败时，该页面显示“因子风洞记录损坏，无法显示验证状态”并标注每项为“验证状态未知”，页面照常打开；损坏文件保持原样，不会被修复或覆盖。记录修好后刷新页面即恢复徽章，无需重启。
- **回测不可变审计绑定**：每次启动回测时，系统将所选外部因子的 `source_hash`、区间 `data_hash` 与匹配的 `audit_run_id` 冻结到回测规格中。即便事后修改或删除了因子文件，打开历史回测报告时展示的仍是当次实验绑定的风洞证据；若当时未体检或版本失配，汇总徽章会诚实标记为 `UNVERIFIED` 或 `STALE`。

## 相关

- [数据风洞](data-wind-tunnel.md)
- [策略风洞](strategy-wind-tunnel.md)
- [AI 辅助开发](ai-development.md)
