# NFR-6003 成交身份门禁核对（parity 树，本片）

Date: 2026-12-04 · 会话：`millionaire-v06-002-parity`
性质：只在本树补一条**回归**（不改生产逻辑、不改等号定价、不改 CE 实盘权限）。
离线 fixture、证据在仓外；未暂存/提交/合并/推送/打标签/发布/部署。

## 1. 结论（先给节点与复验）

NFR-6003 的成交身份门禁**已实现且正确**：持久 PASS 指纹绑定真实 `fill_mode` /
`fill_variant` / `decision_lead_minutes`（收盘提前量 n）/ `decision_time` 与 cutoff 列表。
同一语义复跑稳定；切换 `next_open`/`cheat_on_close`、改 n、或拿 n=3 记录复用给 n=1
都会被拒（STALE / 指纹不一致）。**此前缺一条直接钉住这些不变量的回归**，本片补上。

### 既有精确节点（复用，已复验通过）
- `tests/unit/quantide/service/test_execution_contract_unity.py::test_changing_the_lead_minutes_changes_the_contract`
  —— 证明 `decision_lead_minutes` 属于契约，n 变化即冲突（ablation 契约层）。
- `...::test_contract_records_the_fill_variant_not_just_the_coarse_mode`
  —— 记录 `fill_variant`/`decision_lead_minutes`，`auction_close==close` 同计划。
- `tests/unit/quantide/core/test_strategy_runtime_manager.py::test_restored_backtest_keeps_identical_gate_fingerprint`
  —— **同语义**回测恢复指纹稳定（`next_open` 与 `cheat_on_close` 两参数各一），
  且不会注入 `cheat_on_close_lead_minutes`/翻转 STALE。
- `tests/unit/quantide/service/test_r05_restart_gate.py`
  —— 部署持久化 `gate_fingerprint`/`gate_snapshot`；重启/启动仅快验指纹+PASS，
  不改配置漂移（commission）、框架版本、源码编辑时拒绝并记风控事件；旧版无指纹干净拒绝。

复验：上述 4 个文件合跑 **80 passed**（`test_strategy_gate` 46→47 含本片新增）。

### 真实存储/部署门禁的错配拒绝证据（本片实测，脚本在仓外）
用真实 `canonical_backtest_config → scope_for_local → scope_fingerprint` 与
`_market_verdict`（真实报告存储）核对：

| 场景 | 结果 |
|------|------|
| 同语义 n=3 复跑 | 指纹一致 → **PASS** |
| `cheat_on_close` n=3 → n=1 | `decision_time` 14:57→14:59，指纹不同 → **STALE**，`paper_eligible=False` |
| `cheat_on_close` → `next_open` | `decision_time` 14:57→09:30，指纹不同 → **STALE** |
| n=3 报告复用给 n=1 查询 | cutoff 列表入 `alignment_rules`，指纹不同 → **拒用** |

`load_report` 的 scope-key 回退（仅 strategy/preset/span）即使命中，`badge_for`
仍以 `report.fingerprint != current_fingerprint → STALE` 兜底；
`_verify_deployed_gate_fast` 也独立校验 `report.fingerprint == live_fp`。
故“旧 PASS / n=3 记录误用于 n=1 / 切换 fill_mode 后”均被拒。

## 2. 剩余缺口（本片已补的最小回归）

既有测试覆盖了费用/风险/版本/源码漂移，但**没有**直接断言：
- 切换 `fill_mode`（`next_open` ↔ `cheat_on_close`）使 PASS 失效；
- 收盘提前量 n=3→n=1 使指纹/时刻变化；
- n=3 的 cutoff 记录不能复用给 n=1 身份。

新增（本树，仅测试）：
`tests/unit/quantide/service/test_strategy_gate.py::test_nfr6003_fill_identity_binds_mode_lead_and_cutoffs`
- 用内置 `LightGBM30mStrategy`（唯一能解析 30m `cheat_on_close` 计划的类），
  纯计算、无行情 I/O、0.4s。
- 断言：`execution_spec` 记录 `fill_mode=cheat_on_close`/`decision_lead_minutes=3`/`decision_time=14:57`；
  同语义复跑指纹稳定；n=3→n=1（14:59）指纹不同；`next_open`（09:30）指纹不同；
  多 cutoff（n=3）与单 cutoff（n=1）指纹不同。

**非空证明（红/绿，均在仓外副本）**：
- 把 `execution_spec` 从 `scope_fingerprint` 的哈希中移除 → 该测试在
  `assert fingerprint_n1 != fingerprint_n3` 处 **FAILED**（n=3 与 n=1 指纹碰撞）。
- 把 `decision_lead_minutes`/`decision_time` 钉成常量 → 在
  `assert spec_n1["decision_lead_minutes"] == 1` 处 **FAILED**（`3 == 1`）。
- 原树不改，测试保持绿：`test_strategy_gate.py` **47 passed**。

## 3. 复跑命令

```bash
VENV=/Users/openclaw/workspace/millionaire/.venv/bin/python
cd /Users/openclaw/workspace/millionaire-v06-002-parity
# 新增节点
PYTHONPATH="$PWD" "$VENV" -m pytest -p no:cacheprovider -q \
  "tests/unit/quantide/service/test_strategy_gate.py::test_nfr6003_fill_identity_binds_mode_lead_and_cutoffs"
# 既有门禁/重启/契约/恢复节点
PYTHONPATH="$PWD" "$VENV" -m pytest -p no:cacheprovider -q \
  tests/unit/quantide/service/test_strategy_gate.py \
  tests/unit/quantide/service/test_r05_restart_gate.py \
  tests/unit/quantide/service/test_execution_contract_unity.py \
  tests/unit/quantide/core/test_strategy_runtime_manager.py
```

## 4. 边界与未改项
- 只在本树新增 1 个测试（73 行）；生产逻辑零改动（`strategy_gate.py`/`strategy_wind_tunnel.py`
  mtime 早于本片，探针全在仓外副本）。
- 未改 CE 实盘权限、等号定价裁决、已验成交语义；`check_quality` 4/4 PASS、
  `git diff --check`、`--check-layout` 通过。
- AC6001 实盘装配仍属外部待验，本片不涉及。
