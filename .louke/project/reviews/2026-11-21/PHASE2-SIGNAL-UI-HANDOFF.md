# 第二阶段交接：仿真「信号」/ Shadow-Run「影子信号」与示例预设

日期：2026-11-22
状态：**已实现并本地验证，未提交、未部署**。

## 1. 目标与命名

- 仿真账户新增「信号」页签，Shadow-Run 对照页新增「影子信号」区块。
- 通用策略用户可见名「机器学习选股」，周期单独显示「日线」；主界面不再出现
  「截面」「LightGBM」。模型名只保留在报告详情/技术文档与内部引擎字段。
- 「动量与趋势反转」继续作为示例预设；两个示例复用同一个 LightGBM 引擎。
- 不设旧策略 ID 迁移/别名；`MLMomentumReversalStrategy` 仍是内部 ID 与默认预设
  的 `strategy_id`，用户可见名通过 `DISPLAY_NAME` 映射。

## 2. 数据层：`quantide/service/strategy_signals.py`

新增 SQLite 表 `strategy_signals`（与主库同文件）：

- 主键 `signal_key = runtime_id|source|bar_interval|slot`。写入是**可升级状态机**：
  `awaiting_data` / `failed` 可被后续成功重试覆盖；`ready` / `empty` / `unsupported`
  是终态，不会被重复 tick、重启或后来的失败改写。
- `source` 严格区分 `actual` / `shadow`；两实例不串写。
- 记录字段：`generated_at`（写入时刻）、`data_cutoff`（策略真实可见行情日期，未知为空）、
  `slot`（交易日或闭合槽位）、`status`、`candidates`（候选排名）、`targets`、
  `engine`、`model_ref`、`error`。
- 状态：`ready`（有候选）、`empty`（完成但无候选）、`awaiting_data`（数据未就绪）、
  `failed`（计算失败）、`unsupported`（该周期/策略不做选股）；页面逐种显示，不会折叠成空表。
- 读取路径对已删除/缺失的库文件返回「无记录」，不报 500，也不重建被清理的目录。
- `store_for(path)` 按运行时跟踪库路径取库并缓存（上限 8 个），供会话与影子任务写入；
  UI 仍读 `signal_store`（惰性代理，`app_factory` 中随应用 `rebind_default()` 到同一主库）。

写入时机（**记录真实计算结果，不从成交反推，页面不重算**）：

- 日线影子：`strategy_tasks._run_shadow()` 在 `on_bar` 后写入策略本次发布的 `_decision`；
  数据缺失/异常/策略未就绪也写对应状态。
- 30m 影子：`shadow_intraday._record_shadow_signal()` 对每个闭合槽位写自己的 `shadow`
  记录；该策略不产选股时写 `unsupported`，不伪造 `ready`。
- 实盘/仿真会话：`strategy_session._record_actual_signal()` 在 `on_bar` 后写入
  `actual` 记录；重试态不推进会话/运行游标，成功后才推进。
- 策略若根本不发布 `_decision`（例如 30m smoke 策略），不写任何「已完成」记录。

「缺数据」由策略本次发布的 `_decision.status = "awaiting_data"` 表达（附
`waiting_on` 原因），不再是跨调用的内存标记。

## 3. UI

- `quantide/web/components/signal_panels.py`：`SignalPanel` 统一渲染状态徽章、交易日、
  闭合槽、生成时间、数据截止与候选排名表；`TradeSignalPanel`（actual）与
  `ShadowSignalPanel`（shadow）只读持久记录。
- 仿真交易页：`PositionsOrdersTabs` 在已选账户时新增「信号」页签（只有知道
  `portfolio_id` 时才出现）；账户头部新增「影子信号 →」直达链接。
- 对照页：`/tracking/<id>#shadow-signals` 区块按该账户的运行记录选择同周期/同槽位，
  展示影子自己的信号。
- 策略主面板：移除列表行「选股」与详情页「一键选股」按钮；选股结果改由上述两处入口
  显示实际运行产生的持久信号。
- 策略列表/详情标题显示 `DISPLAY_NAME` + 周期徽章；`DISPLAY_NAME` 不复用
  `__display_name__`，避免 `strategy_info.name` 被改成显示名而破坏按类名加载缓存。
- 选股结果徽章把引擎 id 映射为「机器学习模型 / 线性模型」，原始 `LightGBM` 仍保存在
  模型记录和报告中。

## 4. 示例预设

`quantide/service/factor_presets.py` 新增只读 `EXAMPLE_PRESETS`：

- `ml_stock_selection_daily`：「机器学习选股」（日线，通用默认因子组合）。
- `momentum_trend_reversal`：「动量与趋势反转」（日线，动量+均线斜率+超跌反转）。

两者 `strategy_id` 均为 `MLMomentumReversalStrategy`、`bar_interval=1d`。渲染不落盘；
用户在「因子预设与消融」页点击「保存为我的预设」才走既有风洞校验并写入。

## 5. 验证

| 检查 | 结果 |
| --- | --- |
| `pytest tests/unit/quantide/service` | 1299 passed |
| `pytest tests/unit/quantide/web` | 2609 passed / 2 skipped |
| `pytest tests/unit/quantide/strategies` | 102 passed |
| `pytest tests/unit/quantide/{factors,audit}` + `tests/quality` | 206 passed / 4 subtests |
| 受影响定点组合（信号/交易/策略/预设/影子/示例/作业） | 127 passed |
| `ruff check` / `ruff format --check` / `mypy`（本阶段改动文件） | 通过 |
| `python -m scripts.artifact_paths --check-layout` | 通过 |

测试覆盖：有信号/无信号/失败/缺数据、两实例不串写、生成时间不同、重启回看、
重复 tick 不重写、陈旧选择不复用、30m 每槽位记录、UI 两处入口、示例预设保存与渲染。

所有测试经 `scripts.artifact_paths --run` 在隔离 profile 下运行；真实用户库
`~/.config/quantide/quantide.db` 的 mtime 未变（Nov 21 22:57）。

## 6. 复审修正（第二轮）

第一轮复审提出的 5 项阻塞全部落地，证据如下。

### 6.1 信号写入改成可升级状态机（阻塞 1）

- `StrategySignalStore.record()` 保留 `ON CONFLICT DO UPDATE ... WHERE status IN
  ('awaiting_data','failed')`：等待数据/失败的行可被后续成功重试覆盖；`ready` / `empty` /
  `unsupported` 是终态，后续任何写入（包括新的失败）都不会改写。
- 删除 `StrategySession._recorded_signal_slot` 会话内存去重与策略内
  `_signal_data_missing` / `_last_selection` 复用；改为策略每次 `on_bar` 重置并发布
  `_decision`（`status` + `signal_date` + `data_cutoff`），写入端 `record_decision()` 只读
  本次发布，不会沿用旧内存状态。
- 日线 next-open 路径：`_daily_signal()` 与 30m `_minute_signal()` 在 `awaiting_data` /
  `failed` 时不再推进 `last_decision` / `last_signal_slot` / `last_bar`，下一次 tick 会重试，
  成功后升级同槽记录。
- `_signal_already_processed()` 只有在该槽已存在**非重试态**记录时才视为已处理。

确定性回归（无 sleep、无轮询）：

| 用例 | 断言 |
| --- | --- |
| `test_waiting_slot_upgrades_to_ready_on_the_retry` | 真实 `on_bar` 两次调用（`asyncio.Event` 控制数据就绪）：先 `awaiting_data`，后升级 `ready` 且候选/目标正确、`error` 清空 |
| `test_ready_slot_is_not_rewritten_by_a_later_tick` | 同槽第二次不同排名不覆盖 |
| `test_a_restarted_engine_does_not_reuse_the_previous_decision` | 新引擎对象无 `_decision` 时写入返回 False，旧记录不变 |
| `test_old_in_memory_selection_is_not_reused_after_restart` | 仅带 `_last_selection` 的旧状态写不进任何行 |
| `test_awaiting_data_is_upgraded_by_a_ready_retry` / `test_failed_is_upgraded_by_a_ready_retry` | store 层升级语义 |
| `test_finished_slot_is_not_downgraded_by_a_later_failure` / `test_empty_is_final_and_not_overwritten` | 终态不被失败或新结果覆盖 |

### 6.2 影子视图按同槽对照（阻塞 2）

- 新增 `preferred_slot(store, portfolio_id, run=...)`：以持久记录的 `MAX(slot)` 为准，运行记录里
  的 `last_tracking_slot` / `last_tracking_date` 只作为候选参与取最大；不再用「最后一次成功」游标
  隐藏后续等待/失败。
- `/tracking/<id>` 的「影子信号」区块改为**并排显示 actual 与 shadow 两个面板，且钉在同一槽位**，
  上方明确写出「同一闭合槽：<slot>」；某实例在该槽无记录时显示「尚无记录」，不会拿旧槽冒充当前。
- `generated_at` 由写入时刻生成；`data_cutoff` 改为策略真实可见行情日期
  （`_rank_data_cutoff`，两条排名路径都设置），不再用交易日冒充；未知时写空串，面板显示「未知」。
- `on_bar` 每次调用先清空本次状态，再在每条取数失败分支显式 `_data_missing = True` 并记录
  `_decision_waiting_on`；因此 `awaiting_data` 与运行时数据告警同源，不会出现「本次误报 empty」。
  回归 `test_waiting_slot_upgrades_to_ready_on_the_retry` 断言第一次 `_decision["status"]` 为
  `awaiting_data`，第二次为 `ready`，且 store 中同一槽位被升级。
- 30m 路径：`shadow_intraday._record_shadow_signal()` 只有策略确实发布了本次 `_decision` 才写
  `ready/empty`；否则写新增的 `unsupported` 状态并附明确原因「该策略在 30 分钟周期不做选股，
  仅维护运行状态。」——不伪造候选。运行异常仍写 `failed`。
- 记录写入是纯诊断：`safe_record` / `safe_record_decision` 吞掉异常；回归
  `test_shadow_signal_record_does_not_change_the_bar_ledger` 断言记录失败不产生/修改任何
  `dry_run` 或 `actual` bar 行。

### 6.3 不在 import 时建库（阻塞 3）

- `StrategySignalStore` 改为惰性：构造/`rebind()` 只记录路径，首次读写才 `ensure_schema()`；
  读取前检查库文件存在，缺失返回空而不重建目录。
- `app_factory` 改用 `rebind_default()`；模块级 `signal_store` 换成 `_DefaultStoreProxy`，
  属性访问时才解析 `default_store()`。
- 探针证据（`QUANTIDE_CONFIG_HOME` 指向空临时目录，只 import
  `quantide.service.strategy_signals` 与 `quantide.web.components.signal_panels`）：
  修复前 `CREATED: ['.../quantide.db']`（栈落在 `strategy_tracking.py:134 __init__`，
  即 `signal_panels` 顶层 import 了 `tracking_store`）；改为函数内 import 后
  `CREATED: []`。
- 目标名单只保留真正 targets：`_normalise_targets()` 仅保留同时出现在候选里的资产，面板用
  「目标」列标出。

### 6.4 三个「真实 Tushare 请求」测试（阻塞 4）

按被测函数的真实注入点重写 mock，不再 patch 不存在的 `jobs.daily_bars`：

| 用例 | 现在 mock 的入口 |
| --- | --- |
| `test_run_daily_bars_sync_success` / `_handles_failure` | `quantide.service.maintenance.maintain_data` |
| `test_ds_sync_data` | `type(calendar).update`、`type(stock_list).update`、`type(daily_bars).store` |
| `test_run_stock_list_sync_*` / `test_run_calendar_sync_*` | `quantide.data.models.stocks.stock_list.update` / `...calendar.calendar.update` |
| `test_run_daily_snapshot_handles_exception` / `test_run_market_snapshot_handles_exception` | `quantide.service.maintenance.snapshot_accounts` / `snapshot_market` |

组合重跑（顺序 `factors service strategies web audit quality`，`--timeout=45`）：

- 第一阶段记录：3 failed（Timeout） / 4213 passed，失败即上述三条。
- 本次先修三条 mock 后再组合：2 failed / 4213 passed（只剩下面第 4 个真实请求，无 Timeout）。
- 最终（含本轮新增回归）：**4216 passed / 2 skipped / 4 subtests，0 failed，0 Timeout**。
- 顺带修掉同进程下的第 4 个真实请求：`test_build_asset_stats_for_empty_asset` 之前会以空代码
  触发 Tushare 参考行情回退；`_build_asset_stats("")` 现在直接返回空载荷（生产代码早退），
  测试用 `pytest.fail` 守住「空代码不得取数」，`test_build_asset_stats_for_normal_asset` 改为注入
  本地参考 K 线。
- 定点复跑（jobs/datasource/trade_main 三个文件，`log_cli=INFO`）无 `tushare` / `获取从` /
  `Timeout` 日志。

### 6.5 策略内部 ID（阻塞 5）

保留内部 ID `MLMomentumReversalStrategy`，只在类上写 `DISPLAY_NAME = "机器学习选股"`，并在类
docstring 旁写明理由：该类名是持久化标识（`strategy_info.name` 缓存行、运行时 spec、预设
`strategy_id`、ModelStore key、CLI 与既有文档）；用户已确认不迁移旧 ID，改名会让既有行无法按类名
加载。周期仍由 `BAR_INTERVAL = "1d"` 单独显示「日线」，主界面不出现「截面」/「LightGBM」。

## 7. 未做/后续

- 自动内存预算仍另立提交，不混入本次界面改动。
- 不提交、不部署、不触发实盘。

## 8. 部署阻塞修复（本轮，复审后追加）

### 8.1 实际 `on_bar` 异常留下真实信号记录、异常语义不变

修复前只有「非队列日线」分支包了异常；30m 与「队列日线」分支直接抛错，失败槽位没有任何记录。
改动（`quantide/service/strategy_session.py`）：

- 非队列日线抽成 `_run_direct()`（原逻辑不变：只记录本次已发布的决策，不伪造槽位）；
  `1M` 周期原先直接调用 `on_bar` 且同样无记录，也归到这条路径；
- 30m 闭合 bar 抽成 `_bar_on_bar(completed, *, slot, signal_date)`：围绕实际 `on_bar` 调用
  try/except，异常时调用 `_record_actual_signal(..., error=exc)` 后原样 `raise`；
- `_daily_signal()` 对队列 `_dispatch()` 同样处理；两条路径都用 `RETRYABLE_STATUSES` 判断是否
  推进 `last_decision` / `last_bar`；
- `_record_actual_signal()` 的槽位仲裁改为显式规则：
  - 无已知槽位且本次未发布决策 → 不写；
  - 已知槽位且本次未发布决策 → 写 `failed`（含异常类型与消息）；
  - 本次已发布决策（`ready`/`empty`）→ 保留真实候选，**不覆盖成 `failed`**（下单失败 ≠ 选股失败）；
  - 本次发布的决策属于另一天 → 绝不写入本槽位，但本槽位仍记录 `failed`；
  - `store_for` 解析 / 建表 / 写入任一步异常 → 只记 warning，绝不逃逸，也不吞掉策略原异常。
- 回归 `tests/unit/quantide/service/test_strategy_signal_failure.py`（9 条，事件驱动、无重跑）：
  `on_bar` 抛错记 `failed` 并原样抛出（日线 + 30m）；先发布后下单失败保留 `ready` 与真实候选；
  存储查询失败不掩盖策略异常；存储写入失败被吞掉；已确认槽位不重跑；重试槽位在存储故障后仍可重试；
  跨日决策不入本槽位；失败 bar 不推进 `last_bar`。

### 8.2 诊断存储异常不得逃逸、不得改成交/防重语义

- `strategy_signals.record` 改为接受 `SignalWrite` 或关键字字段（`record(write=None, /, **fields)`），
  消除 R0914 locals 超限；`record_decision()` 经 `_signal_from_decision()` 只读本次调用发布的
  `_decision`。
- `_signal_retryable()` 在 try 内解析 `store_for`，查询失败记 warning 并返回 `False`
  （回退到「已处理」），保证诊断故障不导致重复成交。
- 新增 `quantide/service/sqlite_support.open_connection()`（WAL、`Row`、一个工作单元一个事务、
  必关），`strategy_signals._connect` 与 `strategy_tracking._connect` 均委托它，消除重复实现。

### 8.3 import 不再建应用库

- `strategy_signals.signal_store` 早先是 `_DefaultStoreProxy`；本轮把同类的重复连接代码抽到
  `sqlite_support`，`StrategySignalStore` 构造/`rebind()` 仍只记录路径。
- 探针（`$A/import_probe.py`，`HOME` 指向空临时目录，依次 import
  `strategy_signals`、`strategy_tracking`、`app_factory`、`signal_panels`、`pages.tracking`）：
  `CREATED: ['.config/millionaire/.session-key', '.config/millionaire/.session-key.lock']`
  —— 两个模块 import 均 `[]`；剩下两个文件来自 FastHTML 应用工厂自身的 session secret，
  与本信号功能无关。

### 8.4 worker 停止竞态：确定性回归

- `factor_runs.FactorRunWorker._execute()` 在 timer/heartbeat 之前注册 `_active[run_id]`，并在
  注册后立刻检查 `self._stop`（覆盖 `stop()` 先于本次注册的窗口），已置位则立即 `cancel.set()`。
- `tests/unit/quantide/service/test_factor_runs.py`：
  - `test_worker_stop_cancels_never_returns_and_prevents_publish` 增加 executor 进入事件
    （`entered.set()` + `entered.wait(5)`），不再以「RUNNING 行已出现」冒充 executor 已进入；
    `stop(timeout=2)` 后断言取消已传播、线程退出、状态为 cancelled/interrupted/pending、无结果；
  - 新增 `test_stop_that_precedes_registration_still_cancels_the_claim`：`claim` 后、注册前先置
    stop，断言 executor 入口 `cancel.is_set()` 为真且 run 不发布结果（cancelled）。
- 文件 18 条连续 6 次重复运行全通过（确定性）。

### 8.5 质量门禁修复（不放宽门禁、无 suppression、保留业务与测试）

| 失败项 | 修复 |
| --- | --- |
| `ml_momentum_reversal.py` 1050/1000 行 | 排名路径拆到 `quantide/strategies/example/_ml_rank.py`（`MLRank` mixin），策略类多继承 `MLRank`，主文件 1050 → 862 行 |
| `__init__` 51/50 statements | 拆出 `_apply_config()` / `_init_ranking_state()` 两个助手；`__init__` 本身只剩合并配置、别名兼容、`super()` 与两次调用 |
| `_rank_small_universe` / `_rank_for_bar` CCR 18/15 | 取数/面板准备拆 `_small_universe_panel()` / `_replay_panel()`；模型就绪拆 `_rank_model_ready()` / `_replay_rank_ready()`；横截面候选拆 `_ranked_cross_section()`，两条路径各自 ≤ 15 |
| `strategy_signals.record` locals 20/15 | 参数聚合为 `SignalWrite` 数据类（含 `to_params()`），`record(write \| None, /, **fields)` |
| `record_decision` locals 16/15 | 决策翻译拆到 `_signal_from_decision()`，`record_decision` 只剩取 write + 委托 store |
| `strategy_signals` / `strategy_tracking` 的 SQLite 连接重复 | 新增 `quantide/service/sqlite_support.open_connection()`，两处 `_connect` 委托 |

新模块：`quantide/service/strategy_signal_types.py`（状态常量、`StrategySignal`、`SignalWrite`、
`UPGRADE_GUARD_SQL`、`signal_key`）、`quantide/service/sqlite_support.py`、
`quantide/strategies/example/_ml_rank.py`。`strategy_signals` 保留原有名字的兼容导出（`__all__`
不变，另加 `SignalWrite`）。

### 8.6 顺带修复的既有跨测试污染（与本次功能无关）

`test_ml_momentum_reversal.py` 里两条弹窗用例 patch 的是 `strategy_page._get_default_selection_date`
（仅是 re-export），而弹窗实际从 `strategy_selection` 模块解析该名字。于是它们只有在全局
`daily_bars` 恰好未初始化时才通过；同一进程里只要 `service/` 的某些用例初始化过行情库（基线
HEAD 上也会，基线同组合 5 failed），用例就失败。现改为 patch 定义模块 `strategy_selection`，
两条用例与运行顺序无关。

### 8.7 本轮验证

- `python -m scripts.check_quality`：**全 PASS**（exit 0）——`lint-and-line-width`、
  `cognitive-complexity`、`duplication-and-size`、`web-payload`。
- `mypy quantide`：`Success: no issues found in 414 source files`。
- `ruff check` / `ruff format --check`（`quantide` + 本轮测试文件）：通过。
- 组合测试（顺序 `factors service strategies web audit`，`--timeout=45`）：
  **4184 passed / 2 skipped，0 failed**。
- `python -m scripts.artifact_paths --check-layout`：`Repository layout passed`。
- import 建库探针：`strategy_signals` / `strategy_tracking` / `signal_panels` 单独 import 均 `CREATED: []`。
- 真实用户库 `~/.config/quantide/quantide.db` 大小 1921024、mtime **Nov 21 22:57** 未变。

补充：`tests/unit` 全量（5488 passed / 3 skipped）中唯一的失败
`tests/unit/test_app.py::test_module_entrypoint_defers_app_creation_until_server_import`
是**既有**问题：`quantide/app.py` 已传 `warm_cache=True`，测试仍只断言
`{app_config_dir, enforce_single_instance}`。用 `git archive HEAD` 的干净树单独运行同样失败，
与本轮改动无关，也未修改这两个文件；留待负责人决定是更新断言还是调整入口参数。

仍未提交、未部署；由用户复核后决定。
