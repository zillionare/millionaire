# AC-5318 round 5 — AI 因子闭环耗时收口

分支 `codex/v05-003-multi-interval`（HEAD `bb998a1`，未提交工作区）。

## 症状

`tests/e2e/web/test_ai_studio_closed_loop.py::test_web_studio_real_tools_repair_against_local_market`
在 180s 等待窗口内偶发不完成。分段计时（2024 夹具：242 交易日、5,433 标的、
1,293,893 行 × 13 列）显示两个真实工具进程吃掉了绝大部分预算：

| 阶段 | 优化前 | 优化后 |
| --- | --- | --- |
| 风洞 FAIL（`_wind_tunnel_worker`） | 64.75s | 14.84–15.54s |
| 风洞 PASS（`_wind_tunnel_worker`） | 58.84s | 16.16–19.07s |
| IC 研究（`_study_worker`） | 51.31s | 17.86–18.39s |

## 根因（全部在父进程纯 Python 逐行/逐值扫描）

1. `quantide/audit/future.py` 的扰动检查以 Python 循环重算全表：
   `_bounds` 16s、`perturb_frame` 31s、`_future_rows` 8s、
   `_changed_cells` 7.2s、`_first_difference` 8s（FAIL 分支）。
   隔离子进程里的插件计算本身只有约 6s。
2. `quantide/audit/plugin_factor.py::_warmup_violation` 对 5,433 个资产分别
   `filter` + `sort`，合计 3.4s。
3. `quantide/service/factor_study.py::_study_horizons` 对每个持有期重复
   `_prepare_panel`（`panel.to_dicts()` 1.29M 行，3 × 5.7s），
   且把全部 70 余列转成 Python dict。
4. `quantide/factors/universe.py::attach_universe_eligibility` 每个交易日都用
   `frame.filter(date <= trade_date)` 重扫全表 242 次（10.8s），而唯一需要
   回看的规则（20 日均额市值上限）只读最近 20 个交易日。

## 改动（语义不变，只换执行方式）

- `future.py`：`_future_rows` 对 `Date`/无时区 `Datetime` 走 Polars 比较，
  tz-aware/其他 dtype 保留原逐值回退；`_bounds` 走
  `cast(Float64) + is_finite()` min/max；`perturb_frame` 用 `Series.scatter`
  一次写回（整数列先 `round`）；`_changed_cells` 用 `gather` 向量比较并保留
  null 语义；`effective_values` 用 `is_finite().sum()`；新增
  `_first_difference_frame` 向量化快路径（同 schema、非 nested；NaN 按 Python
  `nan != nan` 处理，异常时回退 `to_dicts` 原实现）。
- `plugin_factor.py`：`_warmup_violation` 一次 `sort` +
  `int_range().over("asset")` + 过滤非空，null 资产被显式排除。
- `factors/research.py`：新增 `prepare_panel()`，`study_horizon` 接受
  keyword-only `prepared` 并校验 calendar 一致；`study_panel` 复用一次准备。
- `service/factor_study.py`：`_study_horizons` 只投影
  `asset/date/available_at/open/close/_eligible/<factor>` 后准备一次，
  三个持有期复用。
- `factors/universe.py`：`attach_universe_eligibility` 只 join 一次上市元数据，
  按日期分组后用「截至当日、含前 19 个交易日」的连续窗口调用同一
  `filter_universe_for_date`，逐日诊断输出与全历史版本逐项一致。

## 等价性证据

- `ai_prof/equiv.py`：dates/datetimes/整数/空值/NaN/随机种子逐值比对旧实现。
- `ai_prof/warmup_diff.py`：60 组随机面板（含 null 资产）与旧逐资产循环逐项相等。
- `ai_prof/universe_window_diff.py`：真实 1,293,893 行面板上，
  `_eligible` 标记、schema、`by_date` 诊断与全历史循环完全相等。
- 新增单测：
  `test_future_row_detection_covers_dates_datetimes_and_nulls`、
  `test_first_difference_reports_earliest_row_then_column`、
  `test_attach_eligibility_matches_full_history_date_by_date`、
  `test_attach_eligibility_market_cap_cap_uses_only_the_current_cross_section`、
  `test_multi_horizon_study_prepares_the_panel_once`。

## 取消与 teardown

- `ai_agent.start_agent_round` 记录轮次线程，轮次结束后按 identity 清理
  `_GENERATION`/`_RUNNING`/`_CANCELLED`，避免跨 profile 残留 token。
- 新增 `ai_agent.shutdown_agent_rounds(timeout=5.0)`：取消失败只记日志，
  在单一 deadline 内 join，返回仍未停止的 session 供调用方告警。
- `service/lifecycle.py` 在 `stop_background()`/`shutdown_components()` 之前调用它，
  使工坊轮次先于 profile 数据库关闭结束；超时仍会告警，不掩盖真实故障。
- 新增 `test_shutdown_cancels_and_joins_an_in_flight_round`、
  `test_shutdown_rounds_is_bounded_when_a_tool_ignores_cancel`。

## 仍保留的热点与限界

- `_output_result` ~5.9s：真实隔离子进程重算，保留 cold/warm 隔离语义
  （18 次扰动 + 基线共 24 个子进程，未合并）。
- `perturb_frame` 3.9s / `_changed_cells` 1.3s：单次全表 scatter 与比较，
  已是 Polars 原生路径。
- IC 研究 `attach_universe_eligibility` 2.65s、`collect_pairs` 3×1.7–2.1s、
  `prepare_panel` 0.74s：均为真实 PIT 规则与 Python 逐行标签计算，
  未改截断/复权/PIT/空值语义。
- 未改 120s/150s 子进程预算、180s 等待窗口、质量阈值，也未 mock 风洞/IC。

## 验收退回补丁：混合时区与 ns 精度

首版 `_future_rows` 对 naive `Datetime` 与 aware cutoff 直接调用 Polars 比较，
Polars 抛 `TypeError: datetime time zone ... does not match Series timezone None`
（原 `_is_future` 会把 cutoff 的 tzinfo 赋给 naive 值、保持墙上时间）。
`_before_cutoff` 的 `date_col <= cutoff` 前缀同样会报错，端到端审计走不完。

- 新增共享的 `_aligned_cutoff(series, cutoff)`：
  - `Date`：`cutoff.date()`（与原逻辑一致）；
  - naive `Datetime`：先按 date cutoff 补到 `time.max`，再移除 cutoff 的
    tzinfo，保留墙上时间；
  - aware `Datetime`：naive cutoff 时把列去掉时区（墙上时间）；aware cutoff
    时列与 cutoff 都转成 UTC 比较同一瞬时；
  - 其他 dtype 原样返回。
- `_future_rows` 常见路径（`Date`、naive `Datetime("ms"/"us")`）继续走矢量
  `gt`；naive `Datetime("ns")` 回退标量路径，沿用历史 Python 行转换的
  微秒截断口径（cutoff 后 1ns 不视为未来、1µs 视为未来）。
- `_before_cutoff` 复用同一 `_aligned_cutoff`，使完整
  `future_invariance_check` 前缀不再触发 SchemaError。
- `_first_difference` 对含 `Datetime("ns")` 的 schema 回退 `to_dicts`，避免
  报告旧证据看不到的亚微秒差异。

回归覆盖（`tests/unit/quantide/audit/test_future_perturbation.py`、
`test_plugin_audit.py`）：
- naive 10:00/10:30/NULL + `10:00+08:00` cutoff：当点与 null 不扰动，
  下一槽位扰动；完整审计 PASS/FAIL 均可走完；
- naive 数据 + date cutoff：当日 23:59:59.999999 不扰动、次日扰动；
- aware 列 + naive cutoff（墙上时间）、aware 列 + 同区 cutoff、aware 列 +
  UTC cutoff（同一瞬时）及 `_before_cutoff` 前缀；
- ms/us/ns 与日末边界的 `_future_rows` vs `_is_future` 逐行对拍；
- 30m bar 切窗：10:00 bar 不扰动、10:30/11:00 扰动；插件审计在 naive
  `Datetime("ms")` 行情 + 三个 aware cutoff 下 PASS。

## 验收退回补丁：轮次线程启动/join 竞争

`start_agent_round` 原先把线程放进 `_ROUND_THREADS` 后在锁外 `.start()`；
若 `shutdown_agent_rounds` 恰在此窗口 join，会抛
`RuntimeError: cannot join thread before it is started`。

- 注册与 `thread.start()` 放在同一把 `_ACTIVE_LOCK` 内，shutdown 快照要么
  看不到该轮次、要么看到已启动线程；
- 启动失败时用 `_release_round` 清理 `_ACTIVE`/`_ROUND_THREADS`/generation；
- `shutdown_agent_rounds` 对 `thread.ident is None` 的未启动线程跳过 join，
  仍作为 lingering 返回供告警；
- 新增 `test_shutdown_never_joins_a_round_thread_that_has_not_started`。

## 验证

- `tests/e2e/web/test_ai_studio_closed_loop.py`：5 passed（96–106s）；
  目标用例同负载连续两次 87.1s / 86.4s；最终代码态整文件 98.1s，
  分段 _wind 14.9s/16.3s、_study 18.1s；工坊取消用例单独 5.7s，
  退出后无残留子进程，运行日志无 `NotFoundError`。
- 相关单测分组（审计/因子/PIT/30m/工坊/风洞 UI）286–297 passed；更宽的
  `tests/unit/quantide` 全量 6042 passed, 3 skipped（764s，修复前基线）。
- 时区补丁后复跑 `test_ai_studio_closed_loop.py`：5 passed（97.6s），
  _wind 15.34s/16.63s、_study 18.04s，取消分支 0.10s 结束。
- `scripts.check_quality` 全 PASS，`mypy quantide` 无问题，
  `scripts.artifact_paths --check-layout` 通过，`git diff --check` 无输出。
