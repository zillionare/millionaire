# 第一阶段交接：Web 组合失败根因与生命周期修复

日期：2026-11-22
状态：**已收口，未提交、未部署**，等待主会话复验。

## 1. 原报两处失败的根因

不是收集顺序问题，而是上一阶段新增回归测试的**测试自身污染**：

`tests/unit/quantide/service/test_study_narrow_panel.py::test_study_worker_returns_a_structured_budget_refusal`
直接调用生产入口 `ai_factor_tools._study_worker()`，而它第一步
`_prepare_isolated_worker(payload)` 会用**环境默认配置目录**执行
`db.init(get_app_db_path())`，把进程级 SQLite 单例绑到真实用户 profile 且不解除。

- `test_system_ai_test_saves_successful_probe`：`load_ai_assistant_config()` 读到的
  不是会话刚写入的隔离库。
- `test_paper_route_redirects_to_trade`：`_get_registry(req)` 拿到被污染的账号注册表。

修复：该用例把 `_prepare_isolated_worker` 替换为 no-op，并新增断言——用例前后
`db` 单例的 `(_initialized, db_path)` 必须不变。

## 2. 另外发现的真实缺陷：停止后仍可重启 worker

全量组合跑时另有一处 `OSError: [Errno 66] Directory not empty`（`config-home/factor-tracking`），
落在 e2e 会话的 `TemporaryDirectory.cleanup()`。

**确定性证据（Event 驱动，无 sleep）**：`_startup_catch_up` 是守护线程，`TrackingService.stop()`
只 `join(timeout=10)`；若它超时仍在运行，会继续 `enqueue()` → `WorkerSlot.ensure()` → 新建
`factor-run-*` 轮询线程，并在已删除的配置根下重建 `runs.sqlite`。修复前实测：

```
after start : ['factor-run-0', 'factor-run-1', 'factor-run-0', 'factor-run-1']
after stop  : []
after ensure: ['factor-run-0', 'factor-run-1']   <-- 停止后仍能重启
```

这是**生产代码缺陷**（不只是测试基建）：真实服务停止后也可能被迟到的 catch-up 重新拉起轮询。

### 最小修正（生命周期语义）

`quantide/service/worker_slot.py`

- `WorkerSlot` 增加 `_closed`；`ensure()` 在关闭后抛 `WorkerSlotClosed`，不再建 store 或线程。
- `stop()` = 可复用复位；新增 `shutdown()` = 终止关闭；新增 `reopen()` = 新生命周期重新武装。
- `TrackingService.stop()` 改用 `shutdown_worker()`；`start()` 先 `reopen_worker()`，
  所以**正常重启仍可用**（已实测：新生命周期能正常起 worker）。

`quantide/service/factor_tracking_worker.py`

- `enqueue()` 在关闭后立即返回 `[]`（在读取 profile、建 store 之前）。
- `recover()` 在关闭后返回 `0`，避免 catch-up 重建 store。
- 新增 `shutdown_worker()` / `reopen_worker()` / `worker_slot_closed()`。

`quantide/service/factor_tracking.py`

- `_startup_catch_up()` 开头检查 `worker_slot_closed()`，关闭后直接返回，不重写状态文件。

`quantide/service/factor_study_worker.py`

- 同步新增 `shutdown_worker()` / `reopen_worker()`。

测试侧复位仍用 `stop_worker()`（可复用），只有服务关闭用 `shutdown_worker()`，
因此既有任务测试的“停止后重新提交”语义不变。

## 3. 验证

新增回归 `tests/unit/quantide/service/test_worker_shutdown_lifecycle.py`（4 条）：
关闭后 `ensure()` 被拒、`reopen()` 可恢复、迟到的 catch-up 不重启且不写状态、迟到的
`enqueue()` 不碰 store。

| 检查 | 结果 |
| --- | --- |
| `pytest tests/unit/quantide/{factors,service,strategies,web,audit}` | **4118 passed / 2 skipped / 0 failed**（1742 s） |
| 受影响组合（service + web，含原两处失败） | 通过 |
| `pytest tests/quality` | 42 passed / 4 subtests |
| `ruff check` / `ruff format --check` / `mypy`（改动模块） | 通过 |
| `python -m scripts.artifact_paths --check-layout` | 通过 |

验证脚本（临时目录，未入库）：`.../millionaire-e2e-eef77e4e/phase1/`
`verify_phase1.py`（线程归属 + 关闭终态 + 新生命周期重启 + e2e 会话无残留轮询）、
`probe_lifecycle.py`、`probe_e2e_slow_poller.py`（用 Event 把 stop 卡在轮询中途，确定性复现 teardown）。

全部测试经 `scripts.artifact_paths --run` 在隔离 profile 下运行；真实用户库
`~/.config/quantide/quantide.db` 的 mtime 未变（Nov 21 22:57）。

## 4. 新增 Web 三因子 → LightGBM 回归

`tests/unit/quantide/web/test_three_factor_lightgbm.py`（6 条，离线合成数据 + 显式交易日历）：
预设三因子原样进入策略配置、真实 `select_stocks` 路径引擎为 LightGBM 并按分数降序、
同 seed 结果逐值一致、逐个删因子排名都会改变（证明三因子都真的进入模型）。
风洞门禁仍由 `test_v05_ai_studio.py` 与真实 2.1.0 徽章记录覆盖，本文件不伪造门禁。

## 5. 待办（第二阶段，未开工）

- 「机器学习选股」命名：主界面用「机器学习选股」+ 周期「日线」，不出现「截面」/「LightGBM」，
  模型名只在报告详情/技术文档出现；「动量与趋势反转」保持示例预设。
- 仿真账户「信号」入口、Shadow-Run「影子信号」入口。
- 自动内存预算留到 AI 链路收口后另立提交。
