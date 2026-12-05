# 成交专线联合预检 — parity 侧只读重叠清单（提交给主审）

Date: 2026-12-04 · 生成者：parity 会话（`millionaire-v06-002-parity`，分支 `codex/v06-002-close-parity`）
性质：**只读分析**。未合并、未跨树写生产代码、未暂存/提交/推送/发布；未联网、未启停真实服务、未访问真实账户。
联合快照**由因子树会话生成**（`.louke/project/reviews/2026-12-04/AC6008-JOINT-SNAPSHOT.md`），
本文件**不重复生成**快照，只给 parity 侧的重叠、冲突 hunk、取用顺序与风险。

## 0. 基线与三树

| 树 | worktree | 分支 | HEAD | 本清单角色 |
|----|----------|------|------|------|
| parity | `millionaire-v06-002-parity` | `codex/v06-002-close-parity` | `8640041` | 成交/收盘/30m 收盘决策（本侧） |
| 002 主树 | `millionaire-v06-002` | `codex/v06-002-v05-carryover` | `8640041` | 底座 + 向导/实盘门禁 |
| 因子树 | `millionaire-v06-002-factors` | `codex/v06-002-factor-plugins` | `8640041` | 因子/消融/归因 + AC6008 |

三树同基 `8640041`；改动均为**工作区未提交**。比较基准 = `git diff 8640041` + 未跟踪文件。

## 1. 只读重叠清单（parity 触碰 ∩ 另一树触碰）

按文件精确取交集：

- **parity ∩ 主树（1 个文件）**：`quantide/service/strategy_runtime.py`
- **parity ∩ 因子树（2 个文件）**：
  - `quantide/service/strategy_gate.py`
  - `quantide/strategies/example/lightgbm_30m.py`
- **parity ∩ 主树 ∩ 因子树**：无（三树同触的单一文件不存在）
- **测试文件重叠**：**0**（两两之间没有任何共享测试文件，见 `comm` 结果）

### 1.1 三路合并冲突实测（`git merge-file` base/parity/other，只写 /tmp）

| 文件 | 对照树 | 冲突块 | 结论 |
|------|--------|--------|------|
| `strategy_runtime.py` | 主树 | **0** | 干净合并 |
| `strategy_gate.py` | 因子树 | **0** | 干净合并 |
| `lightgbm_30m.py` | 因子树 | **2** | **需人工裁决** |

## 2. 冲突 hunk（唯一真冲突：`lightgbm_30m.py::_on_bar`）

parity 与因子树都在 `_on_bar` 的“打分 + 发布 + 再平衡”区域改动，语义**互斥**：

- **parity 侧**（收盘决策契约）：用 `rank_slot(self._model, panel, decision.data_bar)`；
  `self._publish(decision, ..., targets)`；`await self._rebalance(ranked, set(targets), order_time(decision))`。
  即：以 `decision.data_bar`（闭合槽位标签）取价、以 `order_time(decision)`（下一开盘/收盘前 n 分钟）
  作为可执行时刻。
- **因子树侧**（AC6004 归因）：`scores = self._model.score(slot)`；`self._remember_decision_context(tm, slot)`；
  `rank_cross_section(slot, scores)`；`self._publish(tm, ...)`；
  `capture_decision(self._model, slot, _naive(tm), targets)`；`await self._rebalance(..., tm)`。

冲突块（`git merge-file --diff3` 输出，节选）：

```
<<<<<<< parity
        ranked = rank_slot(self._model, panel, decision.data_bar)
||||||| base
        ranked = rank_slot(self._model, panel, tm)
=======
        scores = self._model.score(slot)
        self._remember_decision_context(tm, slot)
        ranked = rank_cross_section(slot, scores)
>>>>>>> factors
        targets = [row["asset"] for row in ranked[: self.top_k]]
<<<<<<< parity
        self._publish(decision, "ready" if ranked else "empty", ranked, targets=targets)
        await self._rebalance(ranked, set(targets), order_time(decision))
||||||| base
        self._publish(tm, "ready" if ranked else "empty", ranked, targets=targets)
        await self._rebalance(ranked, set(targets), tm)
=======
        self._publish(tm, "ready" if ranked else "empty", ranked, targets=targets)
        from quantide.service.decision_attribution import capture_decision
        capture_decision(self._model, slot, _naive(tm), targets)
        await self._rebalance(ranked, set(targets), tm)
>>>>>>> factors
```

**语义裁决点（交主审）**：联合后 `_on_bar` 必须**同时**满足
(a) parity 的 `decision.data_bar` 取价 + `order_time(decision)` 可执行时刻，
(b) 因子树的 `rank_cross_section` 打分 + `capture_decision` 归因。
二者不是“取任一侧”，而是需要**合成**：
- 打分：用因子树的 `rank_cross_section(slot, scores)` + `_remember_decision_context`（归因需要模型实例绑定）；
- 时刻：`_publish`/`_rebalance` 用 parity 的 `decision`/`order_time(decision)`，`capture_decision` 用
  `_naive(decision.data_bar)`（而非 `tm`），以保持“决策所读槽位”一致。
这不是任一侧可自动合并的，须人工确认归因的时间戳语义（`tm` vs `decision.data_bar`）后再合成。

## 3. 功能增量取用顺序（parity 侧建议）

按依赖从底到顶，尽量让“干净合并”先落地，冲突最后处理：

1. **共享成交规则（parity-only 新文件，无重叠，最先取）**
   `quantide/service/fill_pricing.py`（`slipped_fill_price` + `clamp_fill_to_limit`）——
   回测/仿真共同底座，被 `backtest_fill_prices.py` 与 `paper_matching.py` 引用。
2. **成交价与 broker（parity-only，无重叠）**
   `backtest_fill_prices.py`、`backtest_broker.py`、`paper_matching.py`、`backtest_orders.py`、
   `backtest_restore.py`、`shadow_broker.py`、`shadow_intraday.py`、`shadow_support.py`、
   `runtime_models.py`、`strategy_engine.py`、`strategy_tasks.py`、`strategy_tracking.py`。
3. **执行配置 / 指纹 / 收盘决策（parity-only 新文件）**
   `backtest_options.py`、`close_decision.py`、`paper_admission.py`、`strategy_session.py`
   （`strategy_session.py` 在基座存在、parity 净增 575 行，因子树未触碰 → 整取 parity）。
4. **`strategy_gate.py`（干净合并，取并集）**
   parity 改 `execution_spec_for`；因子树改 `feature_source_hashes`/`is_builtin_plugin`，区域不重叠，
   3-way 实测 0 冲突。可直接并集，无需人工。
5. **`strategy_runtime.py`（对主树干净合并，取并集）**
   parity 改 `_start_verified_runtime`/`_apply_live_broker_config`/`_prepare_session`；
   主树改 `deploy_to_live` 的 `is_live_mode` + `FeatureUnavailableError` 分支，区域不重叠，
   3-way 实测 0 冲突。可直接并集。
6. **`lightgbm_30m.py`（唯一真冲突，最后人工合成）**
   见 §2，须人工合成打分+归因+时刻。
7. **UI / 测试（parity-only 增量，随各自功能取）**
   `web/pages/strategy_execution_keys.py`、parity 的 `tests/unit/.../test_ac60*`、
   `test_ac6013_*`、`test_shadow_*`、`test_backtest_*`、`test_execution_plan_paths.py`、
   `test_fr_200_slippage.py`、`test_strategy_tracking.py`、`test_lightgbm_30m.py`、
   `tests/e2e/...`。

## 4. 可重建仓外回归探针（不依赖快照，parity 侧自足）

以下命令在**任意 002 主树为底的仓外快照**里可复跑；均为离线临时 profile / 假行情，不触真实服务。

```bash
VENV=/Users/openclaw/workspace/millionaire/.venv/bin/python
SNAP=<联合快照根>            # 例如 /private/tmp/millionaire/.../ac6008-joint-clean 或新合成
cd "$SNAP" && PYTHONPATH="$SNAP" "$VENV" -m pytest -p no:cacheprovider -q \
  tests/unit/quantide/service/test_ac6013_limit_fill_parity.py \
  tests/unit/quantide/service/test_ac6013_tick_slippage.py \
  tests/unit/quantide/service/test_fr_200_slippage.py \
  tests/unit/quantide/service/test_backtest_slippage.py
```

- **成交专线核心（parity）**：
  - `test_ac6013_limit_fill_parity.py`：买限 10.52 / 卖限 10.48 两端落库一致；严格越日价格带两端无成交；
    等号边界钉住（日线拒/分钟与仿真成交，pending 裁决）；单侧限价缺失按本侧执行。
  - `test_ac6013_tick_slippage.py`：0.01 最小价位取整（正/负滑点、半 tick、三位小数、非约束限价）。
  - `test_fr_200_slippage.py` + `test_backtest_slippage.py`：滑点/限价夹取金标准。
- **收盘 / 30m / 影子（parity）**：

```bash
cd "$SNAP" && PYTHONPATH="$SNAP" "$VENV" -m pytest -p no:cacheprovider -q \
  tests/unit/quantide/service/test_ac6001_final_acceptance.py \
  tests/unit/quantide/service/test_ac6001_next_open_order_clock.py \
  tests/unit/quantide/service/test_ac6001_paper_admission.py \
  tests/unit/quantide/service/test_ac6001_live_adaptation.py \
  tests/unit/quantide/service/test_ac6001_shadow_close_chain.py \
  tests/unit/quantide/service/test_shadow_intraday.py
```

- **合并后必须补跑（冲突合成区）**：

```bash
cd "$SNAP" && PYTHONPATH="$SNAP" "$VENV" -m pytest -p no:cacheprovider -q \
  tests/unit/quantide/strategies/example/test_lightgbm_30m.py \
  tests/unit/quantide/service/test_ac6004_decision_attribution.py \
  tests/unit/quantide/strategies/example/test_ac6004_30m_treeshap.py \
  tests/unit/quantide/service/test_execution_plan_paths.py
```

  这组同时覆盖 parity 的 `decision.data_bar`/`order_time` 与因子树的 `capture_decision`/`rank_cross_section`，
  是 §2 合成是否正确的最小探针。

- **质量门禁（仓外快照内）**：

```bash
cd "$SNAP" && "$VENV" -m scripts.check_quality \
  && "$VENV" -m scripts.artifact_paths --check-layout
```

## 5. 风险与交主审事项

1. **唯一硬冲突** `lightgbm_30m.py::_on_bar`：不是取一侧，而是合成打分+归因+时刻；需确认归因时间戳
   用 `decision.data_bar`（parity 口径）而非 `tm`，否则归因槽位与成交槽位会错位。
2. **`strategy_runtime.py` 对主树干净但需并集**：parity 的 `_apply_live_broker_config` 改为“优先读
   runtime 携带的 `ExecutionPlan`”；主树新增 `is_live_mode` + `FeatureUnavailableError` 分支。
   二者不冲突，但并集后要确认 live 启动仍先过 `require_live_trading()`（CE 仍拒绝）。
3. **`strategy_gate.py` 并集**：parity 的 `execution_spec_for` 与因子树的 `feature_source_hashes`
   互不影响；并集后指纹应同时反映“执行规格”与“内置因子不算插件 hash”。
4. **未跟踪新模块必须显式带上**：`fill_pricing.py`/`close_decision.py`/`paper_admission.py`
   为 parity 新文件，`git diff` 不含未跟踪；任何“整树 rsync”快照要确保它们进入且被 import。
5. **本清单不生成快照**：全功能快照由因子树会话的 `AC6008-JOINT-SNAPSHOT.md` 负责；本文件只补
   parity 侧重叠/冲突/顺序/探针。

## 6. 已核对：`_slipped_crosses_daily_band` 注释与实现一致

`paper_matching.py::_slipped_crosses_daily_band` 旧注释称“任一侧未知即关闭”，与实现不符。
实测（离线，`slippage=0.01`，`[9.0, 11.0]`）为**按本侧**判定：

| 场景 | up | down | 结果 |
|------|----|------|------|
| 买（本侧 up 已知） | 11.0 | 缺失 | 越界拒绝（无成交） |
| 买（本侧 up 缺失） | 缺失 | 9.0 | 成交 11.06（不设带） |
| 卖（本侧 down 已知） | 缺失 | 9.0 | 越界拒绝（无成交） |
| 卖（本侧 down 缺失） | 11.0 | 缺失 | 成交 8.95（不设带） |

注释已改为如实描述：买只受 `up_limit` 约束、卖只受 `down_limit` 约束，对侧限价不参与；
仅当**本侧**限价缺失（`<= 0`）时该侧不可执行、回落原资格检查。定价模型未改。
回归：`test_daily_band_is_enforced_per_side_not_all_or_nothing`（4 例）钉住该行为。
