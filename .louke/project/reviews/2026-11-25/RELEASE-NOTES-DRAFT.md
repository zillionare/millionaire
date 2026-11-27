# v0.5 发布说明草案（2026-11-25 起草，2026-11-27 回归更新，未发布）

> 状态：**草案**。仅供维护者审阅后决定是否发布；本文件不改变任何代码或版本号。
> 版本号与分发约定：仓库目前没有 `CHANGELOG`，`pyproject.toml` / `quantide/__init__.py` 的版本是 `0.3.1`，`docs/scope.md` 是“已提供 / 未包含”的既有载体。下面的“版本号建议”只是提议。

## 1. 建议的版本号

| 项 | 现值 | 建议 | 理由 |
| --- | --- | --- | --- |
| `pyproject.toml` `version` | `0.3.1` | `0.5.0` | v0.5 三个 spec（001/002/003）已实现并通过验收核对；0.4.x 从未单独发版 |
| `quantide/__init__.py` `__version__` | `0.3.1` | 与 `pyproject.toml` 同步 | 两处必须一致，否则 `data status` 等输出会自相矛盾 |
| `SAMPLE_VERSION` | `v2` | 不变 | D-36：v0.6 前不再升级样本集 |

若维护者希望先发 0.4.x，则 001（AI 因子风洞工作台）单独作为 0.4.0，002/003 作为 0.5.0。

## 2. 已实现（有测试证据）

### v0.5-001 AI 因子风洞工作台

- 外部因子插件目录、坏文件隔离、源码变更即失效（AC-5001/5002/5003）。
- 因子风洞：契约、冷热缓存、三类未来扰动、黄金用例；四类坏因子判 `FAIL` 并给首个差异（AC-5004/5005）。
- 正交性 Top-5 与 `HIGH_COLLINEARITY`（AC-5006）；具名预设与一键消融（AC-5007/5008）。
- AI 工坊闭环、3 轮修复上限、取消与代际隔离（AC-5027/5028）。
- 30 分钟 Shadow-Run 的逐 bar 对照与重启恢复（AC-5019/5020）。

### v0.5-002 最小数据集与多 Provider 接入

- 六核心 + 两可选数据集的独立 Protocol 与缺失语义（`NULL` 而非 0/1/False）（AC-5201/5203）。
- 数据风洞 L1/L2/L3、五态判定、覆盖下限与必测 case（AC-5210/5212）。
- **Provider 代码与隔离传输（R-02 / R-03 / N-7 / N-8 / R-16 / R-18）**：Web/CLI/AI 全部经受控子进程与 parent-assigned JSON/DataFrame sidecar（含 `O_NOFOLLOW`、64MB 限制与禁 `memory_map`）运行；静态扫描收紧至核心模块白名单并阻断绕过向量（AC-5213/5222/5227）；`provider sync` 报告 `not_writable`/`partial`/`failed` 切片结果；Web 保存改异步并启用发现缓存与自救式损坏提示。
- **当前指纹与覆盖度门禁（AC-5208 / AC-5221 / R-12）**：完整能力声明、样本摘要、校验器版本（`1.1.0+scan-1.2.0`）与注册表锁内重哈希；自定义目录 `source_path` 持久化支持就绪校验（N-9）；`readiness` 按 `(market × trading_day)` 统计覆盖并对 `aux`/`security_history`/`calendar`/`security_list` 坏分区报错。
- 回测/研究启动前的数据就绪门禁：按有效池/市场/窗口/周期判定本地覆盖，不再“目录非空即通过”（AC-5221）。
- `sample install` 幂等与篡改拒绝（AC-5214）；样本集 v2 补齐沪深 `bars:1d` 的 `ex_dividend`/`ipo_first_day`（AC-5215）。
- 初始化向导 30 分钟三档（`example_pool` 默认 / `all_shsz` 后台任务 / `none`），核心初始化不被可选数据集阻断（AC-5218，见 §4 的“剩余预算”缺口）。

### v0.5-003 多周期机器学习策略与策略工坊

- 三个内置策略改名 `LightGBM1DStrategy` / `LightGBM30mStrategy` / `LightGBM1MStrategy`，`STRATEGY_ID` 取类名（D-23/D-38）。
- 30 分钟策略：8 个闭合槽位决策、forming bar 不触发、截面 top-k、T+1 可实现标签、D-39 日历前序日对齐与 null 行训练剔除（AC-5303/5304/5305/5306/5311）；新增 30m 聚合与日线一致性 L3 检查（`consistency.py`，AC-5307）并接入向导/CLI/Web/AI/策略报告徽章；预设驱动已支持 30m 选用任意 1d 内置/插件及 30m 插件因子（N-2 / D-40；1M 预设延至 v0.6 待确认）。
- 策略风洞 S1–S5、无幸存者偏差重放（保留停牌/次新/退市并签名停牌状态与 `index_weight` 切片，R-08 / R-11）与五态徽章；**进入仿真必须当前指纹 `PASS`**，重启校验持久化 `gate_fingerprint` 与 `PASS` 报告且支持并发部署锁（AC-5316/5317/5318 / R-05）。
- 本地签名市场：日线 / 30m / 1M 三条真实回测→门禁→首次仿真部署的 HTTP 旅程（AC-5318）。
- 涨跌停封死不成交、停牌 bar 拒绝撮合（`TradingHaltedError`，R-08）、限价缺失拒绝成交、未成交意图记录（AC-5310）。
- `LightGBM1DStrategy` 补齐 `REQUIRED_DATASETS`（AC-5313）。
- 策略工坊（`artifact_kind=strategy`）与策略 Skill（AC-5319/5320）。

## 3. 行为变更（升级须知）

- **回测默认滑点 0 → 0.001**：`main` 无此默认，升级后同参数回测的收益会变化。显式传 `slippage: 0.0` 可得旧结果。
- **费用键 `stamp_tax` 别名统一生效并在冲突时报错（R-04 / N-6）**：`stamp_tax` 会统一折算到 `stamp_duty` 计费（覆盖回测、影子盘、风洞、仿真部署与重启），同参数回测收益会随 `stamp_tax` 生效而变化；同时传入数值冲突的费率/滑点别名会直接报错。
- **`cheat_on_close_time` → 收盘前 n 分钟（D-47），30m 暂不支持 `cheat_on_close`（N-1）**：日线决策时点改为“当日交易日历收盘时间 − n 分钟”，`n` 默认 3（默认 A 股收盘 15:00 即 14:57）；历史回测恢复记录优先保留原 `cheat_on_close_time`（N-10），不再盲目被全局默认值改写，而旧版未写入该字段的配置则按新规则执行；类上声明非法 `cheat_on_close_lead_minutes` 将直接抛 `ValueError`。**30 分钟策略在 v0.5 显式禁止开启 `cheat_on_close`（拟 v0.6 设计再开放，待维护者确认）**。
- **`auction_close` 与 `close` 合并并日历驱动（D-47 / R-10）**：两者都解析为同一个 `cheat_on_close` 计划，`fill_timing="auction_close"`/`"close"`、`cheat_on_close=True` 作为别名解析一致；集合竞价起点与决策时刻全部由 `Calendar.session_close_time` 动态推导（默认 A 股 15:00 收盘、集合竞价窗口 14:57–15:00），非空不可加载策略类路径或非法类声明 `cheat_on_close_lead_minutes` 将 fail-closed 报错。
- **跨周期因子开放至 30m 且训练剔除 null 行（D-39 / D-40 / N-2）**：30m 策略可通过预设选用任意日线内置/插件因子及 30m 插件因子；日线因子按 D-39 交易所日历严格取已收盘前一交易日对齐，且 30m 模型训练前会直接剔除跨周期列为 null/NaN 的行（不再补 0）；v0.5 下 30m 固定 `include_forming_bar=False`，15:00 槽位同样读取 `d-1`。**1M 预设驱动因子暂推至 v0.6（待维护者确认）**。
- **策略指纹收窄（D-48）、无幸存者偏差与重启不自动恢复（R-01 / R-05 / R-08 / R-11）**：`quantide/` 框架模块不再进策略指纹，改为签名用户策略及其导入的用户模块/子包与插件源码；风洞重放保留全生命周期与停牌资产，并将停牌状态、`index_weight` PIT 切片与实际所用因子集合纳入指纹（旧 `PASS` 会随本次结构与 `quantide.__version__` 升级转为 `STALE`）。**升级后正在运行的仿真策略不会自动恢复**：重启时将核验持久化 `gate_fingerprint` 与 `PASS` 报告，指纹不一致或缺少指纹的旧 spec 会降级为 `blocked` 并记录关键风控事件，需重新通过门禁后部署。
- **回测撮合拒绝停牌、预热严格校验与 32 指纹保留策略（N-4 / N-11 / R-08）**：回测撮合遇到 `volume <= 0`、`price_status == "suspended"` 或缺失 `close` 时拒绝成交（`TradingHaltedError`）；预热不足（含 `available == 0`）由静默截短改为显式拒绝，规则策略不再受 80 日硬下限限制，且按本次有效 `config` 的 `train_window` 校验预热；每策略 `by_fingerprint` 上限为 32 条并优先保护已部署/保存运行态使用的指纹；研究消融合约纳入 `decision_lead_minutes`（旧合约将显示为 `STALE`）。
- **Provider 扫描收紧、注册表报错、覆盖度重算与同步状态（R-03 / N-8 / R-12 / R-16）**：静态扫描收紧至模块白名单并升级 `CHECKER_VERSION`（`1.1.0+scan-1.2.0`），旧自定义 Provider 可能由 `PASS` 转为 `STALE`/`FAIL`；结构损坏的 `registry.json` 直接报错（`ProviderRegistryError`）并提示自救，不再悄悄回退内置源；`readiness` 覆盖度改为按 `(market × trading_day)` 统计并对 `aux`/`security_history`/基础元数据坏分区报错；`provider sync` 对只读或部分切片失败返回 `not_writable`/`partial`/`failed` 与切片明细。

## 4. 已知限制（v0.5）

| 项 | 现状 | 相关 |
| --- | --- | --- |
| 北交所 `bars:1d` 的 `suspended`/`resumed` | 无真实来源，仅北交所判 `INCONCLUSIVE`；**v0.5 已知限制**（D-37） | AC-5215 / AC-5225 |
| 30 分钟聚合与日线一致（D-42 / W-1） | 除首末相等、high/low 包含、量额 ≤2% 校验及五端徽章外，既有 v2 样本 `000040.SZ 2024-07-10` 因 BaoStock 离线不可达未重抓，L3 按设计发出非阻塞 `WARN` | AC-5307 |
| Provider 静态扫描（R-03 Step 1）与子进程环境 | AST 白名单为 best-effort 防护（Step 2 独立进程对照拟 v0.6）；子进程环境仅清理 `SAMPLE` 相关变量，数据获取所需密钥（如 `TUSHARE_TOKEN`）仍传给 Provider 子进程 | AC-5213 |
| 提前收盘日历覆盖表默认为空（D-47） | 时钟与撮合链路已由 `Calendar` 动态推导，A 股默认表保持 15:00 收盘 | AC-5206 / D-47 |
| 滑点后成交价未按最小价位取整（如 8.008） | 回测与仿真规则一致，不影响一致性；v0.6 处理 | — |
| `dev_stubs` 尚保留开发期开关 | D-49 规划 v0.6 移至独立开发启动脚本 | — |
| 52xx/53xx 机器 AC 矩阵与 e2e 合成夹具 | `v05` scope 共 **81** 项（79/79 active covered，`AC-5224` withdrawn，`AC-5325` deferred / D-41）；e2e 已通过 `tmp_path_factory` 实时生成合成夹具，全量 0 skip（D-45 / R-19） | AC-5223 / AC-5321 |

## 5. v0.6 计划

| 项 | 现状 | 相关 |
| --- | --- | --- |
| **30m `cheat_on_close` 重新设计开放（N-1，待确认）** | v0.5 为阻断 15:00 当日日线前视显式禁止 30m 开启 `cheat_on_close` | AC-5304 / N-1 |
| **1M 预设驱动因子（D-40，待确认）** | 30m 已全面支持预设驱动；1M 策略仍使用月度固定特征 | AC-5315 / D-40 |
| R-03 Step 2（跨进程样本对照） | 当前为 Step 1 AST 白名单与 `CHECKER_VERSION` 门禁 | AC-5213 |
| 跨周期因子子集消融、含跨周期因子的 SHAP 可复现 | 未实现（D-41） | AC-5325 |
| 五个 30m 内置因子走因子风洞 30m 路径 | 内置 30m 因子当前由金标准断言覆盖，30m 插件因子已入面板（D-43） | AC-5323 |
| `all_shsz` 的 BaoStock 剩余预算展示 | 只有进度与北交所提示（D-44，BaoStock 无公开额度接口） | AC-5218 |
| dev stub 模式移出生产代码（D-49） | `quantide/` 内的 `dev_stubs_enabled()` 分支与 `--stub` 改为独立开发启动脚本 | — |
| 实盘部署的风洞门禁（R-05 实盘半边） | 社区版一律拒绝实盘，未加 | AC-5318 |
| 滑点成交价按最小价位取整 | 当前未取整 | — |
| P2 清单（`polars.hash_rows` 摘要稳定性、`lightgbm_1d` 漏 `daily_basic`、R-20 本地默认不禁网、AI 自报 `STRATEGY_ID` 越权、CLI 退出码、provider check 同目录 import 等） | 保持现状 | — |

## 6. 发布前需由维护者确认的事项（2026-11-27 回归更新）

此前 D-39～D-49 已有裁决项见 [DECISIONS.md](file:///Users/openclaw/workspace/millionaire/.louke/project/reviews/2026-11-24/DECISIONS.md)；回归收尾后**仍需维护者最终确认**：
1. **N-1（30m `cheat_on_close`）**：确认 v0.5 显式禁用该选项，并在 v0.6 重新设计盘中日线规则后再开放。
2. **D-40（1M 预设驱动因子）**：确认 1M 预设驱动延后至 v0.6（`AC-5315` 已加决策说明）。
3. **R-05（仿真重启核验）与 R-12（覆盖度口径）**：确认重启改用持久化 `gate_fingerprint` + `PASS` 报告校验（升级不自动恢复），以及 `readiness` 按 `(market × trading_day)` 逐格统计覆盖。
4. **W-1（`000040.SZ 2024-07-10` 样本）**：确认是否在联网可达 `baostock.com:10030` 的环境重新取数核实并刷新 sample manifest。

## 7. 发布前必须为绿的门禁

- `tests/unit` + `tests/ground_truth` + `tests/quality`（禁用外网）：**6641 passed, 2 skipped, 330 warnings, 4 subtests passed**（980.79s；2 skipped 为 `tests/unit/quantide/web/pages/test_v0204_b08_strategy_helpers.py::{test_empty_history_frame, test_gateway_broker_basic}`）。
- `tests/e2e`（禁用外网）：**320 passed, 21 deselected, 0 failed, 0 skipped, 0 xfailed**（543.70s；21 deselected 为 `private_only`/`e2e_live_smoke`）。
- `.venv/bin/python -m scripts.check_quality` 四项 PASS（`lint-and-line-width`、`cognitive-complexity`、`duplication-and-size`、`web-payload`）；`.venv/bin/python -m mypy quantide` 483 文件无错；`.venv/bin/python -m scripts.artifact_paths --check-layout` 通过；`git diff --check` 干净；`.venv/bin/mkdocs build --strict` 通过。
- `.venv/bin/python -m scripts.artifact_paths --run .venv/bin/python scripts/run_v05_acceptance.py`：覆盖 `v05` 共 81 项（79/79 active covered，`AC-5224` withdrawn，`AC-5325` deferred / D-41），436 passed。
