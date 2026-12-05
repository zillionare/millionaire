# AC-6006 / FR-6005 — 正式接入（窗口键 + 父端工件 + 真实 spawn 边界）

Date: 2026-12-04 · 实现者：因子树会话（`millionaire-v06-002-factors`）
依据：`millionaire-v06-002`（002 权威）`interfaces.md` §4 的 2026-12-04 复核补充。
性质：在原树落真实入口 `run_provider_check`；未暂存/提交/合并/推送/打标签/发布/部署；
未碰真实服务数据与 README/图片。

## 0. 复审发现与修正

独立证据 `ac6006-requests-independent.1PLrzK/window-oracle.json`：
同一 `SH bars:1d` 在 1 月、2 月两段合法声明，预期 2 键实际 1 个不同键；两份全交被报重复，
只交一份却过完整性检查。根因两条：

1. `request_key` **未包含 start/end**，两窗口坍缩为同一键。
2. 文件名含 `:`（`bars:1d`），**不适用于 Windows**。

修正后（已实现并实测）：

- **请求身份含窗口**：`request_identity(dataset, market, interval, start, end)`；
  `request_digest` 对全部五元组做 sha256；两窗口得到两个不同键。
- **父端分配可移植文件名**：`portable_filename` 把 `:` 等非字母数字统一替换为 `_`
  （`bars:1d`→`bars_1d`），后缀加 16 位 digest 保证唯一、跨平台。
- **齐全性 + 元数据 + 实际工件 + 合计大小/行数**：父端 `_plan_requests` 独立重算同一计划，
  `_verify_plan` 校验：重复/缺少/未预期键、请求元数据一致、工件路径与父端分配一致、
  工件存在且大小与报告一致、合计行数/字节不超预算。
- **读取只用父端分配位置**：`_verified_shards` 用 `_plan_requests` 重建对照输入，
  **不采用产出子进程回报的路径**，提供方路径不能作为对照侧读取授权。
- **真正触发小预算**：测试用 `monkeypatch` 把 `MAX_TOTAL_OUTPUT_ROWS` 设为 1 跑真实链路，
  由父端工件检查或对照子进程预算检查实际拒绝，而非只断言常量。
- **真实 spawn 记录模块集合与 PID**：两个子进程在各自任务结束时写
  `boundary_record`（`{"pid", "has_samples", "has_compare", "has_provider"}`），
  测试读取子进程自写文件，不用同一解释器 `sys.modules` 差分或手工删除模拟隔离。

## 1. 两进程职责（真实入口）

- **产出子进程** `_produce_child`：import Provider（discovery/registry/static_scan/ports/schema），
  **不 import samples/compare**；Step 1 AST 扫描先跑；按父端 `out_dir` + 共享
  `portable_filename` 每个完整请求写一份受限 parquet。
- **对照子进程** `_compare_child`：import samples/compare/wind_tunnel，**不 import 任何 Provider**；
  只读父端 `_verified_shards` 传入的路径；L1/L2/L3 + 分钟一致性；报告在此合成。
- **父进程**：`_plan_requests` 规划 → `_verify_plan` 校验 → `_verified_shards` 授权读取 →
  `_finish_check` 编排；不读样本、不比帧。

## 2. 失败诊断（稳定非 PASS）

| 情形 | 诊断 |
|------|------|
| 重复键 | 产出分片存在重复请求键，不能记 PASS |
| 缺键 | 产出缺少请求键：<key>，不能记 PASS |
| 未预期键 | 产出包含未预期请求键：<key>，不能记 PASS |
| 元数据不符 | 产出请求元数据不匹配：<key>，不能记 PASS |
| 工件路径不符 | 产出工件位置与父端分配不一致：<key>，不能记 PASS |
| 工件缺失 | 产出工件缺失：<name>，不能记 PASS |
| 工件大小不符 | 产出工件大小与报告不一致：<name>，不能记 PASS |
| 合计超预算 | 产出总行数/总字节超过上限 |

## 3. 验收用例（`tests/unit/quantide/data/datasets/test_provider_two_process.py`，14 项）

- 窗口入键：`test_request_key_includes_the_window`；`test_request_key_is_market_and_interval_specific`。
- 可移植名：`test_portable_filename_has_no_colon_and_is_unique_per_window`。
- 真实双窗口：`test_two_windows_produce_two_distinct_shards`（2 键 2 分片）。
- 缺一窗非 PASS：`test_missing_window_is_a_stable_non_pass`。
- 父端校验：重复/缺少/未预期/元数据不符/工件路径不符 各一项。
- 真实小预算：`test_total_budget_is_actually_enforced`（`MAX_TOTAL_OUTPUT_ROWS=1` 跑真实链路）。
- 真实 spawn 边界：`test_produce_and_compare_children_record_own_modules_and_pid`
  （两个子进程各自写模块集合 + PID；产出有 Provider 无 samples/compare，对照有 samples/compare 无 Provider）。
- Step 1 保留：`test_static_scan_still_refuses_before_compare`。
- 真实 CLI 红绿：`test_normal_and_bad_units_through_the_real_entry`（正确 PASS、单位错误 FAIL + volume 差异）。

## 4. 独立复现（仓外，`ac6006-window-oracle/`）

- `window-oracle.json`：两窗口 `n_keys=2, distinct_keys=2`；文件名
  `bars_1d_SH_1d__39ae31f40674d0a3.parquet` / `bars_1d_SH_1d__883f20f34a8074f6.parquet`
  （**无冒号**）；只交一窗 → INCONCLUSIVE（非 PASS）。
- `ac6006_dup_oracle.py`：只交一份 → `产出缺少请求键：…，不能记 PASS`；
  两份同键 → `产出分片存在重复请求键，不能记 PASS`。
- 说明：单月窗口 `bars:1d` 行数低于 `L2_MINIMUMS=(200,3)`，故双窗口各为 INCONCLUSIVE 是覆盖不足
  的正确判定，不是键缺陷；两窗口确实是两个不同键、两份不同工件。

## 5. 回归与门禁

- 数据集 + AI provider/workbench：**404 passed**。
- provider CLI/currentness + 两进程用例：**83 passed**。
- web/workbench/wind-tunnel UI：**48 passed**。
- `scripts.check_quality` 四项全 PASS；`--check-layout` passed。

## 6. 边界与不做

- 用正常 provider 输出与无害数字单位错误 fixture；不构造逃逸/绕过工具；不声称恶意代码沙箱。
- 未改 002 主树、未跨树覆盖；未暂存/提交/合并/推送/发布/部署；未碰真实服务数据/README/图片。
- 仅改 `quantide/service/provider_runner.py` + 新增/更新测试文件。
