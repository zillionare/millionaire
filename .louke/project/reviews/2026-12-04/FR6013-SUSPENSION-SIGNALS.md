# FR-6013 停牌判定多信号 — 离线评估（仅评估，不改规则）

Date: 2026-12-04 · 因子树 `millionaire-v06-002-factors`（`codex/v06-002-factor-plugins` 工作树）
依据：`.louke/project/specs/v0.6-002-v05-carryover/spec.md` FR-6013。
性质：**只读离线评估**。未改任何 parity/撮合/运行时语义，未联网，未重跑 AC-6004，
未暂存/提交/合并/推送/打标签/发布/部署，未触碰真实服务、数据、README 或图片。

FR-6013 要求：评估在 `volume<=0` 之外增加 `price_status` / 显式停牌标记作为联合判定
信号的可行性与成本；若评估认为单信号已足够，记录理由并关闭，不强制改代码。

结论先行：**当前数据链下不建议把 `price_status` / 显式停牌标记提升为撮合与选股的
"联合判定信号"**。理由不是"标记不可靠"，而是：本仓上游已把停牌语义统一收敛为
`volume==0`，`price_status` 在样本与真实链路上与 `volume==0` 完全一致（冗余），而
显式停牌标记与 `volume>0` 冲突时会被快照层**拒绝**而非用于判定。把标记接入撮合会在
`price_status` 已经丢失的重放帧上制造一条新的、与快照层不一致的判定路径，破坏
回测/仿真一致性（NFR-6001），成本高、收益为零。建议维持 `volume<=0` 单信号，并在
`interfaces.md` 记录该决定与重评估条件（spec FR-6013 第 2 条允许）。

---

## 1. 现有停牌判定链（权威事实，按代码位置）

停牌不是单点判断，本仓在不同层用不同信号，且**判定强度并不一致**：

| 层 | 位置 | 实际信号 | 备注 |
|---|---|---|---|
| 数据映射 | `data/datasets/builtin.py:139` `map_tushare_daily` | `vol==0 → price_status="suspended"` 且 OHLC 置 NULL | Tushare 日线唯一的停牌来源就是 `vol==0` |
| 数据映射 | `data/datasets/builtin.py:248` `map_baostock_minute` | 硬编码 `price_status="ok"` | 30m 从不产出 suspended 行 |
| 数据集契约 | `data/datasets/validation.py:118` `_status_value_consistency` | `ok` 必须有值；非 `ok`/`suspended` 必须 NULL | 停牌行保留行、OHLC 全空或全正 |
| 快照签名 | `service/local_market_rules.py:96` `extract_row_suspension_flags` | 读 `price_status=="suspended"` 或 `is_suspended` | 仅用于标记集合，不决定撮合 |
| 快照签名 | `service/local_market_rules.py:211` `extract_suspensions` | `volume==0` ∪ 行标记 ∪ 显式表 ∪ 30m 全日零量 | 合并出停牌键 |
| 快照校验 | `service/local_market_rules.py:291` `_check_suspended_ohlc` | 停牌行 `volume` 必须为 0 | **标记与 `volume>0` 冲突即拒绝** |
| 运行时撮合 | `service/backtest_fill_prices.py:20` `ensure_bar_tradable` | `price_status=="suspended"` 或 `volume<=0` 或 `close is None` | 读的是**行内字段** |
| 选股 | `factors/universe.py:405` / `_ml_support.py:189,726` / `_ml_support.py:942` `_eligible_universe` | 只看 `volume>0` | 不看 `price_status` |
| 一致性 | `data/datasets/consistency.py:122` `_is_row_traded` | 先看 `price_status`，再看 OHLC/`volume` | 仅用于 30m-vs-1d WARN 对比 |

关键结构性事实：**重放帧不含 `price_status`**。
`service/local_market_snapshot.py:79` 的 `DAILY_COLUMNS = tuple(STANDARD_BAR_COLUMNS)`，
而 `core/bar_schema.py:7` 的 `STANDARD_BAR_COLUMNS` 是
`date, asset, open, high, low, close, volume, amount, adjust, is_st, up_limit, down_limit`
——**没有 `price_status`**；`MINUTE_COLUMNS` 同样没有。`write_local_market` 写盘时按
`DAILY_COLUMNS`/`MINUTE_COLUMNS` select，`prepare_local_market` 再把这两张表接到
`daily_bars`/`minute_bars`。因此 `ensure_bar_tradable` 在真实重放里看到的行永远没有
`price_status`，它实际只能靠 `volume<=0` 和 `close is None` 生效。

---

## 2. 信号在各支持源/周期的可用性、字段含义与缺值

| 源 / 周期 | `volume` | `price_status` | 显式停牌标记 | 缺值语义 |
|---|---|---|---|---|
| Tushare `bars:1d` | 有，手 | 有，`ok`/`suspended`（仅由 `vol==0` 推导） | 无 `is_suspended` 列；可用 `suspensions.parquet` / `*.suspensions.json` 显式表 | `suspended` 行 OHLC 为 NULL；`ok` 行不允许 NULL |
| BaoStock `bars:30m` | 有，手（`volume/100`） | 有列但**硬编码 `ok`**，永不产出 suspended | 无；缺失会话靠 `fetch_trading_status` 的 `tradestatus` 判定后写入 `minute_gaps` 的 `.suspensions.json` | 30m 没有内建停牌行；缺行=可能停牌或缺口，需显式证据区分 |
| 实时/仿真快照 `QuoteSnapshot` | 有，手（`core/domain/events.py:31`） | **无该字段** | 无 | 停牌只能靠 `volume` 为 0 或报价缺失 |
| 重放帧（已签名） | 有 | **无该列**（见 §1） | 已折叠进 `suspensions.parquet`，但运行时不再读取 | 停牌行在重放里表现为 `volume==0` 且 OHLC 为 NULL |

样本集 `quantide/assets/samples/v2`（提交内的固定 fixture）实测（见 §4 证据）：
`bars:1d` 2977 行中 `price_status=suspended` 67 行、`volume==0` 67 行，二者**完全重合**，
`status_only(vol>0)=0`、`volume_only(status!=susp)=0`；`bars:30m` 352 行中 suspended 16 行、
`volume==0` 16 行，同样完全重合。即：在真实可得的样本里 `price_status` 对 `volume==0`
没有任何增量信息。

---

## 3. 隔离固定输入下的实际判定：相符 / 冲突 / 缺失

用真实生产函数（`map_tushare_daily` / `map_baostock_minute` / `extract_row_suspension_flags` /
`extract_suspensions` / `_split_suspended_rows` / `ensure_bar_tradable` / `_is_row_traded` /
`filter_universe_for_date`）对固定单行输入跑六种组合（`fr6013-eval/probe.py`，输出
`probe-report.json`）：

| 场景 | volume | price_status | 显式表 | 30m全零 | 快照停牌键 | 撮合 `ensure_bar_tradable` | 一致性 suspended | 选股(volume) |
|---|---|---|---|---|---|---|---|---|
| 全部相符（零量+状态+表+30m） | 0 | suspended | 是 | 是 | 1 | `TradingHaltedError` | True | 剔除 |
| 仅零量 | 0 | ok | 否 | — | 1 | `TradingHaltedError` | True | 剔除 |
| 仅状态、量>0 | >0 | suspended | 否 | — | 1 | `TradingHaltedError` | True | **保留** |
| 仅显式表、量>0 | >0 | ok | 是 | — | 1 | **允许成交** | **False** | **保留** |
| 仅30m全零、日线量>0 | >0 | ok | 否 | 是 | 1 | **允许成交** | **False** | **保留** |
| 正常 | >0 | ok | 否 | — | 0 | 允许成交 | False | 保留 |

读法：

- **相符**（前两行）：`volume==0`、`price_status=suspended`、显式表、30m 全零都指向停牌，
  四层一致；撮合拒绝、选股剔除。
- **冲突**（"仅状态、量>0"）：`ensure_bar_tradable` 因行内 `price_status` 拒绝成交，
  但选股（只看 `volume`）仍保留，且该状态在真实重放帧中**已不存在**——同一份数据在
  快照层判停牌、在选股层判可交易、在重放层又变成可成交。这是当前最危险的语义分叉。
- **冲突/缺失**（"仅显式表"、"仅30m全零"）：快照层识别为停牌键，但 `ensure_bar_tradable`
  与选股都不读显式表，所以撮合允许成交、选股保留。也就是说"显式标记"只在快照/一致性层
  生效，**并不进入撮合或选股**。

进一步，用真实签名/物化/重放链验证"标记 vs `volume>0`"（`probe_materialized.py`，
输出 `materialized-boundary.json`）：

| 固定输入 | 快照签名结果 | 重放帧 |
|---|---|---|
| Tushare 零量、OHLC 全 NULL、`price_status=suspended` | 接受，停牌表 1 行 | 无 `price_status`，当日 `volume=0`、`close=NULL` |
| 显式表 + 零量 + OHLC 全 NULL | 接受，停牌表 1 行 | 无 `price_status`，`volume=0`、`close=NULL` |
| 显式表 + **`volume>0`** + 正常 OHLC | **拒绝**：`本地日线停牌标记与成交量矛盾（共 1 行 volume!=0）` | — |
| `price_status=suspended` + **`volume>0`** + 正常 OHLC | **拒绝**：同上 | — |
| 正常 | 接受，停牌表 0 行 | `volume=10^6`、`close` 正常 |

结论：快照层已把"显式标记与 `volume` 必须一致"作为硬约束（`_check_suspended_ohlc`），
冲突输入根本进不了重放；能进重放的停牌行一定是 `volume==0`。所以在**当前链路**上，
把 `price_status`/显式标记作为撮合或选股的额外信号，除了在"量>0 但标记停牌"这种
被拒绝的输入上之外，与 `volume==0` 等价——没有可观察的行为增量。

---

## 4. 成本与影响面（若强行接入"联合信号"）

要让 `price_status` 真正进入撮合/选股，需要穿过下面这条链，改动面大且会触碰一致性不变量：

1. **列契约**：`core/bar_schema.py:7` 的 `STANDARD_BAR_COLUMNS` 不含 `price_status`；
   `local_market_snapshot.py:79` 的 `DAILY_COLUMNS`、`MINUTE_COLUMNS` 都据此派生。
   加列会改动 `datafeed.py`、`bar_views.py`、`data/models/minute_bars.py`、
   `factors/plugins.py`、`local_monthly_snapshot.py` 等所有引用点（`grep` 到 10 个模块）。
2. **重放一致性**：`write_local_market`/`prepare_local_market`/`offline_market` 会把新列带进
   重放帧；但实盘 `QuoteSnapshot` 没有 `price_status`，要新增实时字段并让 `tencent`/
   `tushare_realtime` 填它——否则回测与实盘再次分叉（NFR-6001）。
3. **指纹/门禁**：快照 digest 覆盖 `DAILY_COLUMNS`，加列会改变所有历史快照签名，令旧
   PASS/门禁记录失效（NFR-6003 需要重新计算）。
4. **撮合语义**：`ensure_bar_tradable` 已经读 `price_status`，但重放帧没有它；要真正生效
   必须让重放帧保留该列，等于把停牌判定从"快照一次性折叠成 `volume==0`"改成"运行期再判
   一次"，制造两条判定源。
5. **选股语义**：`_eligible_universe`/`filter_universe_for_date` 只读 `volume`，要加标记需
   改选股与 PIT 资格，并同步 `_ml_support` 的 historical eligibility。
6. **测试面**：`tests/ground_truth/datasets/test_schema_oracles.py`、
   `test_minute_daily_consistency.py`、`test_validation.py`、`test_store.py`、
   `test_wind_tunnel.py`、`test_compare.py` 等固定了列集与停牌语义，需要同步更新。

收益侧：在样本 67/67（日线）、16/16（30m）`price_status` 与 `volume==0` 完全重合；Tushare
的 `price_status` 本就由 `vol==0` 推导；BaoStock 30m 从不产出 suspended。可观察到的
"标记比 `volume` 多识别出的停牌"为 **0 行**。而代价是改 10+ 模块、改签名、可能破坏
回测/仿真一致性与既有金标准。收益为零、成本与风险非零。

---

## 5. 是否应改规则 —— 依据与建议

**依据：**

1. 上游语义已收敛：Tushare `price_status` 由 `vol==0` 推导；BaoStock 30m 恒 `ok`；
   实盘 `QuoteSnapshot` 无该字段。三个源都无法提供比 `volume==0` 更强的停牌信号。
2. 样本实测零增量：日线 67/67、30m 16/16 完全重合，无一行"仅标记停牌"。
3. 冲突输入被快照层拒绝：显式标记/`price_status` 与 `volume>0` 同时出现会被
   `_check_suspended_ohlc` 拒绝，不会进入重放；能进重放的停牌行必为 `volume==0`。
4. 重放帧不含 `price_status`：撮合实际只能靠 `volume<=0`/`close is None`，加"联合信号"
   等于要求改列契约与重放，触碰一致性不变量与指纹门禁。
5. 现有分叉已是事实：选股只看 `volume`，`ensure_bar_tradable` 还看行内 `price_status`，
   但这个字段在重放里不存在——继续叠加信号只会加深分叉，而不是收敛。

**建议（spec FR-6013 第 2 条允许的关闭路径）：**

- **维持 `volume<=0`（及 `close is None`）作为停牌判定的权威单信号**，不把
  `price_status`/显式标记提升为撮合/选股的联合判定。
- 把 `price_status`/显式停牌标记保留在**数据校验/一致性/快照签名**层（现状即是），
  用于"拒绝矛盾输入"和"30m-vs-1d WARN"，而不是用于交易决策。
- 在 `interfaces.md` 记录：该决定、理由（上游三源均不提供更强信号、样本零增量、冲突输入
  被拒绝、重放帧无该列）、以及**重评估触发条件**——若未来出现某个源能提供与
  `volume` 独立且可信的停牌标记（例如官方 PIT 停牌表覆盖全历史且与成交量可冲突），
  再重新评估。
- 若维护者仍决定接入，最小可行切口应是"把显式停牌表在**快照层**折叠进 `volume==0`
  等价表示"（已经基本如此），而**不是**在撮合/选股加第二条判定——后者成本与风险见 §4。

---

## 6. 证据与复现（全部在仓库外）

目录：`/private/tmp/millionaire/64ee9db29116/fr6013-eval/`

- `probe.py` → `probe-report.json`：六种固定输入的相符/冲突/缺失矩阵（§3 上表）。
- `probe_materialized.py` → `materialized-boundary.json`：真实签名→物化→重放链上
  "标记 vs volume>0" 的接受/拒绝与重放列集（证明重放帧无 `price_status`）。
- 样本统计来自提交内 `quantide/assets/samples/v2`（只读），由本机 Polars 读取，无网络。

复现命令（只读，隔离临时目录）：

```
../millionaire/.venv/bin/python /private/tmp/millionaire/64ee9db29116/fr6013-eval/probe.py
../millionaire/.venv/bin/python /private/tmp/millionaire/64ee9db29116/fr6013-eval/probe_materialized.py
```

已跑的相关既有测试（未改动、仅确认当前语义）：
`tests/unit/quantide/data/datasets/test_minute_daily_consistency.py`、
`tests/unit/quantide/service/test_local_market_snapshot.py`、
`tests/unit/quantide/data/datasets/test_validation.py` —— 53 passed。

## 7. 边界声明

本轮只做离线评估与记录，未改任何 parity/撮合/运行时路径，未联网取真实行情，未重跑或
改动 AC-6004，未触碰 README/图片，未暂存/提交/合并/推送/打标签/发布/部署。结论供主审
核实后登记到权威表；权威表不在本轮改动范围内。
