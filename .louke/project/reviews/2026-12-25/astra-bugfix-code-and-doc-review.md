# Astra 近期 Bug 修复深度 Code Review 与文档 Review

- **审查日期**：2026-12-25
- **基准提交**：`5aecdb89`（分支 `codex/provider-memory-optimization`）+ 当前工作区改动（45 个修改文件、4 个新增生产模块、2 个新增测试文件及 `.louke/project/reviews/2026-12-24/` 两份验收报告）
- **审查结论**：整体修复精准命中现场根因，但**当前工作区不建议直接提交**——存在 **1 项 P0 阻塞级回退**、**4 项 P1 高严重度逻辑/竞态缺陷**、**5 项 P2 边界/质量问题**及 **5 项文档同步偏差**。

---

## 一、Code Review 问题清单

### P0 / 阻塞级（提交前必须处理）

#### [CR-01] 工作区意外回退了 Windows 分钟聚合器关闭竞态修复（`8101976e`）
- **位置**：
  - `quantide/service/minute_bar_aggregator.py:80-150`
  - `tests/unit/quantide/service/test_minute_bar_aggregator.py`
- **问题**：当前工作区 diff 与 commit `8101976e`（`fix minute aggregator shutdown race on Windows`）完全相反：
  - 移除后台线程启动前固化时区的逻辑，重新在守护线程每次采样时经 `market_now()` 访问 SQLite 设置库；
  - 将 `stop()` 等待超时从 `5.0s` 降回 `2.0s`，且未检查 `thread.is_alive()` 即置空 `self._thread`；
  - 移除 `_loop()` 中的 `if self._stop.is_set(): break`；
  - 删除回归测试 `test_background_clock_is_detached_from_settings_store`。
- **影响**：`.louke/project/reviews/2026-12-24/mini-two-clean-acceptance.md` 已注明打包时不得不手动排除这两处工作区改动；若直接提交将重新引入 Windows 关闭竞态。
- **修复建议**：将上述两个文件完整恢复到 `HEAD`（`5aecdb89`）版本。

---

### P1 / 高严重度（逻辑缺陷 / 竞态 / 静默失效）

#### [CR-02] `_notify_daily_ready` 在 `daily_bars` 完成后过早广播，早于 `daily_basic` / `index_bars` / `index_weight` 落盘
- **位置**：
  - `quantide/service/data_sync.py:174-193`、`467-472`
  - `quantide/data/models/sync_task.py:16-24`
  - `quantide/service/strategy_tasks.py:276-288`
  - `quantide/service/data_readiness.py:163-201`
- **根因**：`SYNC_STAGES` 执行顺序为 `calendar → stock_list → daily_bars → daily_basic → index_bars → index_weight → minute_bars`。新代码在 `stage == "daily_bars"` 刚完成就发布 `DATA_SYNC_COMPLETED_TOPIC`（`completed=True`），且 `data_readiness_monitor.is_daily_ready()` 仅校验日线 7 列，不校验 `daily_basic` / `index_weight`：
  1. **数据竞态与双实例偏差**：`LightGBM1DStrategy` 选池依赖 `daily_basic.attach`（`quantide/strategies/example/_ml_panel.py:88`）和 `index_weight`（`quantide/strategies/example/_ml_universe.py:180`）。`daily_bars` 刚完即触发影子 `run_eod`，此时当日 `daily_basic`/`index_weight` 尚未同步，影子会使用前向填充的昨日市值或旧成分；若仿真实例稍晚在 `daily_basic` 落盘后运行，两边辅助数据口径不一致。
  2. **30m 策略被过早且重复触发**：`_on_sync_completed` 遍历全部 `self._attached`（含 30m 策略）执行 `run_eod`，会在 `minute_bars` 完成前先触发一次，并在 `done` 与 `jobs.py` 完成时再次触发。
  3. **跨夜补同步未覆盖**：`_notify_daily_ready` 要求 `params.start_date <= now.date() <= params.end_date`。凌晨 01:30 补同步前一交易日 `tail` 窗口时 `now.date() > params.end_date`，若后续 `minute_bars` 失败，该通知不会触发。
- **修复建议**：
  - 将日级就绪广播延迟到计划内所有非分钟日级阶段（`daily_bars`、`daily_basic`、`index_bars`、`index_weight`）全部完成之后、进入 `minute_bars` 之前（并避免整批成功后重复触发同一消费动作，或明确区分 `stage` / scope）；
  - 对跨夜补同步场景允许针对 `overnight_day(now)` 检查日线就绪并通知；
  - 避免在 `minute_bars` 尚未完成前以 `daily_bars` 阶段事件驱动 `30m` 策略 `run_eod`。

#### [CR-03] 配置了风控程序且持有隔夜仓的日线 `next_open` 仿真策略，盘前补选永久不可达
- **位置**：
  - `quantide/service/strategy_session.py:135-143`
  - `quantide/service/daily_selection.py:22-37`
  - `quantide/service/sim_broker.py:524-567`
- **根因**：`StrategySession.tick()` 在 `self.risks` 非空时把 `recover_paper_selection(self, now)` 放在 `if not self._factors_ready(now): return` 之后。
  - 在生产严格因子模式下，`PaperBroker.factors_ready()` 要求所有持仓满足 `pos.dt == today`；
  - 盘前复权因子按计划在交易日 **09:20** 才拉取（周末全天不会拉取）；
  - `overnight_day(now)` 在交易日 **09:15**（`AUCTION_START`）即截止。
- **影响**：只要日线 `next_open` 仿真策略挂载了任意风控程序且持有隔夜仓，周末全天和次日 00:00–09:15 期间 `_factors_ready(now)` 恒为 `False`，`recover_paper_selection` 永远不可达；到 09:20 因子就绪时已过 09:15 窗口。
- **修复建议**：`recover_paper_selection` 仅读取前一日收盘只读视图（`ShadowBroker`）计算历史收盘信号并写入 `next_open` 意图，不依赖当日盘前因子也不提交实时委托；应无条件放在 `if not self._factors_ready(now): return` 之前执行，并补充带 `risks` + 隔夜持仓 + 未就绪盘前因子的回归测试。

#### [CR-04] `prepare_paper_universe` 未纳入 `_PANEL_CACHE` 缓存键，模块级缓存可能静默覆盖已锁定的股票池
- **位置**：
  - `quantide/service/paper_universe.py:48-60`
  - `quantide/strategies/example/lightgbm_1d.py:686-708`、`783-790`
  - `quantide/strategies/example/_ml_panel.py:204-213`
- **根因**：`prepare_paper_universe` 只清空了实例级 `strategy._cached_norm_panel = None`，未将锁定后的 `strategy._universe_assets`（或 `runtime_id` / 窗口锚点）加入 `_panel_cache_key(signal_date)`。
- **影响**：当 `on_bar` 调用 `_ensure_backtest_panel` → `_restore_cached_panel` 命中进程级 `_PANEL_CACHE` 时（例如同进程存在两个同配置但不同启用日/换池窗口的仿真实例，或盘后重启预热阶段刚写入同日缓存），`restore_panel_entry()` 会用旧的 `entry.universe_assets` / `universe_start` / `universe_end` 覆写策略实例属性，静默破坏刚锁定的仿真共享池。
- **修复建议**：将显式锁定池标识（如 `tuple(self._universe_assets or ())` 的摘要或元组）纳入 `_panel_cache_key`，或在 `_restore_cached_panel` 中校验 `entry.universe_assets == self._universe_assets` 后才允许复用。

#### [CR-05] `recover_paper_selection` 原地污染活体策略模型状态且未隔离异常；`_can_replay` 与 `prepare_replay_model` 存在潜在冲突
- **位置**：
  - `quantide/service/daily_selection.py:96-113`
  - `quantide/strategies/example/lightgbm_1d.py:430-441`
  - `quantide/strategies/example/_ml_rank.py:165-170`
  - `quantide/service/strategy_tasks.py:497-511`、`655`
- **问题**：
  1. **活体策略模型状态未恢复**：`prepare_replay_model(day)` 直接覆写 `session.strategy` 的 `_model`、`_model_ref`、`_loaded_model_hash`、`_model_train_end`、`_model_effective_from`、`_model_provenance`，`recover_paper_selection` 的 `finally` 仅恢复了 `broker` 与 `_current_time`。对小池路径（`custom_assets <= 10`），`_ensure_live_rank_model` 见 `if self._model is not None: return True` 不会重载 `latest` 模型，导致实盘次日继续使用前日回放的旧模型，与影子盘立即分叉；若 `prepare_replay_model` 返回 `False`，还会把原本正常的活体 `_model` 留在 `None`。
  2. **异常未隔离**：`recover_paper_selection` 中 `await session._daily_signal(moment, view=view)` 未捕获异常，一旦补选抛错会沿 `tick()` 冒泡导致原本健康的实时策略运行时变为 `failed`。
  3. **`_can_replay` 提前拦截**：`strategy_tasks.py:497-511` 的 `_can_replay` 检查 `model_store.metadata(runtime.config.get("_model_key", ""))` 的 `latest.effective_from <= day`；若 `runtime.config` 中存在 `_model_key` 且 `latest` 指向次日模型，`_replay_through` 会在进入 `_run_shadow` → `prepare_replay_model` 前直接记缺口返回。
- **修复建议**：
  - `recover_paper_selection` 在 `try/finally` 中保存并完整恢复模型相关属性（或像影子路径一样在隔离的临时策略实例上执行历史补算），并对补算异常做日志记录与退避隔离，避免击穿主循环；
  - 对支持 `prepare_replay_model` 的 `1d next_open` 仿真影子回放，避免 `_can_replay` 用 `latest` 的 `effective_from` 提前拒绝历史补算。

---

### P2 / 中等（边界缺陷、归因不准确、可维护性风险）

#### [CR-06] 维护失败时主源预算被分钟源错误污染，且已成功阶段的旧缺口未被关闭
- **位置**：`quantide/service/maintenance.py:640-699`
- **问题**：
  1. `tail` 窗口前 6 阶段（Tushare）成功、仅第 7 阶段 `minute_bars`（BaoStock）失败时，`_record_backfill_failure` 仍调用了 `budget.observe(RuntimeError(error))`——而 `budget` 是主源（Tushare）预算，导致 BaoStock 网络错误错误惩罚 Tushare 限频/熔断状态。
  2. 同一场景下因为 `ran == False`，`_run_backfill_window` 不会对 `done` 中已成功落盘的 `daily_bars`/`daily_basic`/`index_bars` 调用 `_resolve_gap`，遗留日线缺口无法及时消警。
- **修复建议**：按 `_failed_datasets` 解析出的实际失败源决定是否记录到主源 `budget`；对 `done` 中已完成且属于 `window.datasets` 的数据集执行 `_resolve_gap`。

#### [CR-07] `read_sample_window` 在 `st_status` 无样本交集时跳过 Provider 调用，且 `pl.concat(parts)` 缺类型容错
- **位置**：
  - `quantide/data/datasets/scope.py:179-207`
  - `quantide/service/provider_preview.py:49-63`
- **问题**：
  1. 当 Provider 声明的 `st_status` 窗口与内置样本无交集时（`days == []`），`read_sample_window` 直接返回宿主构造的 `empty_frame("st_status")` 而不调用 `read(request)`，绕过了对 Provider 方法是否崩溃或违反 L1 schema 的检测。
  2. 末尾 `pl.concat(parts)` 未处理不同日期间空表列类型（如 `Null` dtype）与非空表列类型不一致产生的 `SchemaError`，会将单个日期的空表/schema 偏差直接变成崩溃而非交由 L1 报告。
- **修复建议**：`days` 为空时仍调用一次 `read(request)`（保留 L1 契约检查）；多日合并前过滤或以安全策略处理非空分片，同时保留 L1 对非法列类型的检测能力。

#### [CR-08] 交易日历 Arrow 时区比较修复不完整
- **位置**：
  - `quantide/data/models/calendar.py:87`、`451-485`、`592-598`、`973-975`
- **问题**：本次只修复了 `day_shift` 与 `CalendarFrameOperations.floor`，同文件的 `week_shift`、`month_shift`、`_floor_idx`、`_session_dates` 仍直接传入 `pa.scalar(start)` / `pa.scalar(x)`，传入带上海时区的 00:00–07:59 `datetime` 时仍会因 Arrow 转 UTC 偏移少算一天。
- **修复建议**：抽一个统一的 `_as_exchange_date(value)` 辅助函数并覆盖上述所有 Arrow `date32` 比较入口，补充 `week_shift`/`month_shift`/`count_day_frames` 的 00:00–07:59 aware `datetime` 单测。

#### [CR-09] `quote_observation` 回调无锁并发与跨夜延迟日线的对照盲区
- **位置**：
  - `quantide/service/quote_observation.py:473-545`、`584-612`
- **问题**：
  1. `_on_sync_completed` 在 `MessageHubWorker` 线程运行且未持 `self._lock`，而 `_pending_comparisons` 同时匹配 `{"WAITING", "OBSERVING"}`，在 15:30 收尾阶段可能与采样线程 `_save(path, state)` 并发写同一状态文件。
  2. `_on_sync_completed` 在 `now.time() < 15:30` 直接返回，若前一日日线推迟到次日凌晨跨夜补同步完成，处于 `WAITING` 的前一日观察不会自动对照。
  3. 用户点击停止（`_pause_requested = True`）瞬间工作线程若恰好触发 `EMFILE`/`ENFILE`，当前分支直接 `return` 未写入 `paused=True`，30 秒后 watchdog 会将用户主动暂停的任务重新启动。
- **修复建议**：`_on_sync_completed` 对前一日（`day < now.date()`）的 `WAITING` 记录不受 `15:30` 时间门槛限制，并在比较/写回前通过 `self._lock` 避免与仍在运行的同草稿采样线程竞争；`EMFILE` 分支若 `_pause_requested` 为真时避免自动拉起或尽最大努力保留暂停意图。

#### [CR-10] 文件行数贴近 1000 行质量门禁红线与局部结构问题
- **位置**：
  - `quantide/data/sqlite.py`（1000 行）、`quantide/service/strategy_session.py`（1000 行）、`quantide/service/provider_runner.py`（999 行）、`quantide/data/models/calendar.py`（998 行）
  - `quantide/service/provider_preview.py:535-540`
  - `quantide/data/datasets/factor_history.py:11-63`
- **问题**：
  1. 四个核心模块已贴顶 `docs/quality.md` 的 Pylint `C0302 <= 1000` 物理行门禁，修复上述问题时极易超线，建议顺手抽出小模块留出安全余量。
  2. `provider_preview.py:535-540` 的 `_assess_factor` 在 `_invalid` 早退时返回 `{"ok": False, "error": ...}`，缺少 `"assets": [], "rewritten_rows": 0, "requests": [], "errors": []`，与 `_factor_summary` 返回结构不一致。
  3. `factor_history.py:54-63` 的 `group_by("asset").agg(...last())` 建议显式 `.sort("_last")` 或 `maintain_order=True` 以保证跨 Polars 版本的确定性。

---

## 二、Documentation Review 问题清单

#### [DOC-01] `docs/paper-trading.md` 与实际实现存在三处偏差或边界缺失
- **位置**：`docs/paper-trading.md:31-43`
- **问题**：
  1. 第 31 行表述“当天日线落盘并通过就绪检查后，系统立即通知影子运行和行情观察。后续的分钟线下载即使失败，也不会撤销这条通知。”实际代码在 `daily_bars` 后立即通知，早于 `daily_basic`/`index_bars`/`index_weight` 三个日级阶段（需与 [CR-02] 一并校准）。
  2. 第 43 行统一写成“交易日 08:00 还会复查影子记录”，但实际仅 `1d next_open` 仿真为 `08:00`，`cheat_on_close` 与 `30m` 策略早间任务仍为 `08:30`（`strategy_tasks.py:84-85`、`259-265`），建议写清区分。
  3. 第 33 行共享股票池说明建议补充适用边界：仅对未指定 `custom_assets` 的动态选池 `LightGBM1DStrategy` `next_open` 生效，不适用于 `cheat_on_close` 或自定义策略。

#### [DOC-02] `docs/data-wind-tunnel.md` 超时口径与停牌字段措辞易引起歧义
- **位置**：`docs/data-wind-tunnel.md:37`、`47`、`72`
- **问题**：
  1. 第 37 行只写“子进程（默认 60 秒）超时”，未说明 AI 工坊风洞预算为 `120` 秒（`ai_provider_tools.py:38`）、接入预检超时为 `150` 秒（`provider_preview.py:36`），与验收报告“保留 120 秒风洞预算”显得口径不一致。
  2. 第 47 行“不再有 `price_status="suspended"` 或 `*_status` 列”与第 72 行“涨跌停价仅当独立样本已确认停牌且两侧价格都为空时才允许省略该行”并排易误解；建议明确第 47 行仅指 `bars:1d`/`bars:30m`，而 `limit_price` 使用独立的 `status == "suspended"` 列。

#### [DOC-03] `docs/quote-extensions.md` 边界条件可再补全
- **位置**：`docs/quote-extensions.md:21-23`
- **问题**：建议补充说明两项实际行为：主动暂停的观察在盘后日线同步完成时不会自动对照；若按 [CR-09] 决定保持 `15:30` 门槛，则需如实说明跨夜补同步不会在 `15:30` 前自动触发前一日观察对照（或按 [CR-09] 修复后文档自然一致）。

#### [DOC-04] `docs/data-providers.md` 与 `docs/ai-development.md` 未同步说明样本哈希升级与流式预检
- **位置**：`docs/data-providers.md:121`、`docs/ai-development.md:86`
- **问题**：本次更新了 `v3` 样本集 `st_status.parquet` 与 `limit_price.parquet` 哈希（旧自定义历史源将变为 `STALE` 需复检），并将复权预检改为按月流式摘要、将 ST 改为按样本日读取；建议在 `docs/data-providers.md` 预检/样本章节同步说明。
- **已确认一致**：`skills/millionaire-provider-authoring/SKILL.md` 与 `.github/skills/millionaire-provider-authoring/SKILL.md` 完全同步，且与 `quantide/service/ai_provider_context.py:80-84` 契约一致。

#### [DOC-05] 验收报告文件权限与敏感/内网信息确认
- **位置**：`.louke/project/reviews/2026-12-24/mini-two-clean-acceptance.md`
- **问题**：
  1. 文件权限为 `0600`（同目录其他文件为 `0644`），提交前建议统一为 `0644`；
  2. 报告包含测试机内网链接 `（地址已隐藏）` 及本机路径 `~/...`，若随公开仓库提交需确认是否保留或脱敏。

---

## 三、已核验通过的亮点修复

- **SQLite 线程连接泄漏修复**（`quantide/data/sqlite_lifetime.py` + `quantide/data/sqlite.py`）：线程局部独占 `ConnectionLifetime` + `weakref.finalize` 搭配 `RLock`，解决短线程退出 FD 泄漏，设计干净且有 300 线程回归测试。
- **收盘校正防跨日污染**（`quantide/service/strategy_tasks.py:569-572`）：严格校验 `actual`/`dry_run` 均属目标日，防止落后快照被误写为当日快照。
- **`v3` 样本集与 `limit_price` 停牌校验**（`quantide/assets/samples/v3/manifest.json`、`quantide/data/datasets/wind_tunnel.py:409-418`）：全部 8 个样本文件 SHA-256 与行数已独立校验 100% 吻合；BSE `st_status` 为 64 行 / 3 日（2 正 62 负），满足门槛。
- **`factor_switch.py` 向量化重构**（`quantide/data/datasets/factor_switch.py:159-163`、`290-303`）：消除逐标的循环过滤，性能和内存表现大幅改善。
- **周末维护截止日与观察时间展示修复**（`maintenance.py`、`minute_backfill.py`、`studio_quotes.py`）：准确且测试充分。

---

## 四、建议修复优先级与验证清单

1. **立即处理（提交阻断）**：还原 [CR-01]（`minute_bar_aggregator.py` 及测试），统一 `mini-two-clean-acceptance.md` 权限。
2. **核心逻辑修复**：依次修复 [CR-02]（日级阶段就绪时机）、[CR-03]（带风控策略的盘前补选顺序）、[CR-04]（`_PANEL_CACHE` 缓存键包含锁定股票池）、[CR-05]（补选模型状态恢复与异常隔离 + `_can_replay` 一致性）。
3. **边界加固与文档同步**：处理 [CR-06]–[CR-10] 与 [DOC-01]–[DOC-05]，顺手拆分逼近 1000 行的模块以保留质量门禁余量。
4. **验证门禁**：修复完成后按 `docs/quality.md` 重跑目标单测、`python -m scripts.check_quality`、`python -m mypy quantide`、`mkdocs build --strict` 与 `python -m scripts.artifact_paths --check-layout`。
