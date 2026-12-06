# 成交专线联合预检 — `_on_bar` 合成（v2：保留 `bindings=` 生产元数据）

Date: 2026-12-04 · 生成者：parity 会话（`millionaire-v06-002-parity`）
性质：**只在仓外临时目录**合成与验证；不改任何原树生产文件，不重做主树+因子全量快照，
未暂存/提交/推送/发布；未联网、未启停真实服务、未访问真实账户；全部离线临时 profile / 假行情。

## 0. v1 → v2 修正（主审回归）

v1 合成把真实训练构造从 `MinuteRankModel(bindings=self._bindings)` 改成
`MinuteRankModel(feature_ids=self.feature_ids)`，仅为迁就 parity 测试双桩只接受 `feature_ids`。
后果（主审 oracle `ac-onbar-independent.wKh14U/binding-oracle.json`）：

```
selected: [["bias_5","1d"]]      # 策略选中的日线因子
fitter_sees: [["bias_5_d1","30m"]]  # 模型/归因误标为未选中的 30m 同名插件
```

**根因**：`feature_ids` 存的是对齐后的面板列 `bias_5_d1`；`MinuteRankModel._resolved_bindings`
在 `bindings` 为空时会用 `resolve_feature_bindings(feature_ids)` 反推来源，而该函数优先匹配
“字面就叫 `bias_5_d1`”的 30m 插件，于是把选中的日线 `bias_5`(1d) 误标成 30m。

**v2 修正**：生产恢复 `MinuteRankModel(bindings=self._bindings)`（显式携带声明的
`(factor_id, source_interval)`）；把 parity 三个测试双桩（`_InverseLimitDistanceModel` /
`_LimitDistanceModel`×2）扩成同时接受 `bindings` 关键字（测试专用，不丢生产元数据）。

## 1. 合成点（唯一生产改动：`lightgbm_30m.py`）

```python
# on_bar 尾部：因子侧打分一次+归因，parity 侧决策时钟
scores = self._model.score(slot)
self._remember_decision_context(decision.data_bar, slot)   # 归因绑定 data_bar，不是 tm
ranked = rank_cross_section(slot, scores)
targets = [row["asset"] for row in ranked[: self.top_k]]
self._publish(decision, ...)                               # parity 决策时钟字段
capture_decision(self._model, slot, _naive(decision.data_bar), targets)
await self._rebalance(ranked, set(targets), order_time(decision))

# maybe_retrain：显式 bindings（关键，防误标）
self._model = MinuteRankModel(bindings=self._bindings).fit(rows)
```

- **打分一次**、保留实际模型实例+冻结输入；`data_bar` 是数据桶标识，与
  `data_cutoff`/`callback_time`/`order_time` 明确分开；forming 14:57 不因标签 15:00 越读最终行情。
- 其余 parity 方法原样；因子侧新增 `_remember_decision_context`/`explain_decision`/
  `explanation_slots`、`bind_feature_columns` 绑定、`cross_interval_columns` 训练过滤。

## 2. 基线与源哈希

| 项 | 值 |
|----|----|
| 共同基（两树 HEAD） | `8640041d6236d4ccf1b0c510ee3e08fd180f4c8d` |
| parity `lightgbm_30m.py`（合成前） | `95369199d3fb91bced47784fcfb25e9337b82cb2cb220e4967a52d562a183616` |
| factors `lightgbm_30m.py` | `77a3bb1a37c89f309b594c34484df8d00f37dc849c4e6e9b08c5c0b4d1b346be` |
| factors `_ml_intraday.py`（超集） | `399485bc45993094ddab69df2aae1f8382c24294a1f71234ba3b010cc6ebc536` |
| **合成 v2 `lightgbm_30m.py`** | **`5d37812f3c0b57349e2e6bd1a40f96aac1a9bf97968fc471962c3c2ccf01fef3`** |
| 候选补丁：on_bar 合成 | `97f35ce9a5f91a0e6421d791139da958a1cd9643b52e80532bd1237bf46c9759` |
| 候选补丁：parity 双桩 bindings 适配 | `92bb1ba7cd13a4b199326c72f4dfb5df9581a43a562d5f75f57a0290df041938` |
| 候选补丁：AC6004 测试夹具签名适配 | `84356a7ad91f4773c66f0da97a7c92e3444f56af950d2edf7f2ce9d30a764842` |

## 3. 覆盖验证（同存 + 相反排名 + 重名绑定 + 休市跨段）

联合跑 **121 passed**（仓外 v4，且从两原树干净重建 v4 哈希一致、结果一致）：

- **重名绑定 oracle**（`test_precheck_binding_collision.py`，主审场景）：
  选中日线 `bias_5`、另有未选中 30m 插件字面名 `bias_5_d1`。
  - `strategy._bindings == [("bias_5","1d")]`
  - 拟合后 `model.raw_feature_ids == ("bias_5",)`、`model.feature_sources == ("1d",)`、
    `model.bindings[0].input_column == "bias_5_d1"`
  - `explain_decision` 归因成功且指向该日线因子。
  - **红/绿**：把生产临时改回 `feature_ids=` → 本 oracle 变红（`fitter_sees=30m` 误标）；
    恢复 `bindings=` → 变绿。
- **相反排名 forming/final**（`test_precheck_forming_final_synthesis.py`）：
  14:57 forming `slot=15:00`/`targets=['000001.SZ']`/`order_time=14:57`(≠slot)/归因槽位=15:00；
  15:00 final 同 `slot=15:00`/`targets=['600036.SH']`（**相反**）。
- **严格 next_open 消融可复现**：`test_ac6004_source_interval_ablation.py`（18，含真实双跑复现 id/snapshot）。
- **TreeSHAP 可复现**：`test_ac6004_30m_treeshap.py`（18，逐值重复 1e-12、additivity、拒绝重排）。
- **决策归因**：`test_ac6004_decision_attribution.py`（31）。
- **parity 契约**：`test_lightgbm_30m.py`（17）、`test_ac6001_close_decision_slice.py`、
  `test_ac6001_final_acceptance.py`（真实 shadow final / paper forming）。
- **休市跨段 next_open**（`test_precheck_weekend_next_open.py`，本次新增，独立预先写明日期）：
  冻结日历真实周末/连续休市——前一交易日 **2024-01-05（周五）**、休市 **01-06/01-07**、
  下一交易日 **2024-01-08（周一）**。
  - **真实回测**：周五最后闭合槽 15:00 的 next_open 单，落在 **周一 09:30**，
    成交价 = 周一 10:00 桶 **open 9.23**（≠ 该桶 close 9.15、≠ 周五 15:00 close 9.27、
    ≠ 自然次日周六）。`orders/trades.tm == 2024-01-08 09:30`。
  - **历史影子**：`IntradayShadowRunner.run()` 跨该周末重放，cursor 从周五 15:00 跳到
    周一 10:00（不造周末桶）；周一 10:00 桶成交 `tm=2024-01-08T09:30:00`、`price=9.23`，
    周五 15:00 桶 `trades==[]`，intent 清空。
  - **判别性**（非空 oracle）：真实日历 `shift(Fri 15:00) - 30m = Mon 09:30`，
    而“自然次日”= Sat 15:00；两者不等，且 01-06/01-07 均 `is_trade_day==False`。
  - 既有测试仅覆盖午休（11:30→13:00）与相邻日隔夜（15:00→次日 09:30）及节假日**开盘起点**；
    **周末/连续休市的 next_open 成交跨段此前无覆盖**，本片补齐。
  - 该测试在 **parity-only 干净副本**亦 2 passed，证明属 parity 树事实、非因子 overlay 产物。

## 4. 最小可复跑命令（三线采用）

```bash
VENV=/Users/openclaw/workspace/millionaire/.venv/bin/python
EVID=/private/tmp/millionaire/86bf9d000c05/ac6013-joint-precheck-v2-evidence
PC=/private/tmp/millionaire/86bf9d000c05/ac6013-joint-precheck-v4
# 1) 从两棵原树干净重建仓外副本（只读原树，写 $PC）
bash "$EVID/.rebuild-precheck.sh" \
  /Users/openclaw/workspace/millionaire-v06-002-parity \
  /Users/openclaw/workspace/millionaire-v06-002-factors "$PC"
# 2) 联合回归（两成果同存 + 相反排名 + 重名绑定 + 休市跨段）
cd "$PC" && PYTHONPATH="$PC" "$VENV" -m pytest -p no:cacheprovider -q \
  tests/unit/quantide/strategies/example/test_lightgbm_30m.py \
  tests/unit/quantide/strategies/example/test_ac6004_30m_treeshap.py \
  tests/unit/quantide/service/test_ac6004_source_interval_ablation.py \
  tests/unit/quantide/service/test_ac6004_decision_attribution.py \
  tests/unit/quantide/service/test_precheck_forming_final_synthesis.py \
  tests/unit/quantide/service/test_precheck_binding_collision.py \
  tests/unit/quantide/service/test_precheck_weekend_next_open.py \
  tests/unit/quantide/service/test_ac6001_close_decision_slice.py \
  tests/unit/quantide/service/test_ac6001_final_acceptance.py \
  tests/unit/quantide/service/test_ac6001_next_open_order_clock.py
```

实测：干净重建 v4 `lightgbm_30m.py` 哈希 = `5d37812f…fef3`（与 v2/v3 一致），上述 10 文件 **121 passed**
（`tests=121 failures=0 errors=0 skipped=0`）。

## 5. 交主审的候选补丁与风险

**候选补丁（都在 `…-v2-evidence/`，未应用到任何原树）**
- `candidate-lightgbm_30m-on_bar.patch`：parity `lightgbm_30m.py` → v2 合成（on_bar + `bindings=` + 归因）。
- `candidate-parity-doubles-bindings.patch`：三个 parity 测试双桩接受 `bindings`（测试专用）。
- `candidate-ac6004-test-fixture.patch`：因子树 AC6004 策略夹具 `load_pool_bars` 适配合并签名（测试专用）。
- `.synthesize_on_bar.py` / `.adapt_doubles_bindings.py` / `.apply_ac6004_fixture.py`：幂等变换（锚点缺失即报错）。
- `.rebuild-precheck.sh`：整副本重建。
- `test_precheck_forming_final_synthesis.py` / `test_precheck_binding_collision.py` /
  `test_precheck_weekend_next_open.py`：仓外预检专用回归（不进入生产树；三线如需保留，
  可自行落到各自测试目录并保持同样日期/断言）。

**风险 / 裁决点**
1. **生产必须 `bindings=self._bindings`**：用 `feature_ids` 会在“未选中同名 30m 插件”时误标来源
   （本 v2 已修，重名 oracle 红/绿证明）。三线合入时不得回退为 `feature_ids`。
2. **双桩适配是测试侧**：若三线采用不同的测试双桩，需同样让其接受 `bindings`（或显式传 bindings）。
3. **归因时间戳**用 `decision.data_bar`（parity 口径），非 `tm`。
4. **overlay 边界**：本副本只叠加消融/归因所需因子模块；`registry.py`/`orthogonality.py` 保持 parity 版本。
   全功能联合（AC6004 UI / AC6006 / AC6008）仍以因子树全量快照为准。
5. **等号定价**（日涨跌停恰等）仍待维护者裁决，本片未改。
