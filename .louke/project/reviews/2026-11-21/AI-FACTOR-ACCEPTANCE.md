# AI 因子验收记录（mini-two，2026-11-21）

## 环境与授权

- 服务：`http://192.168.0.101:8130`（本机经 `http://127.0.0.1:8130` 访问），版本 `0.3.1.gds6O6`。
- 行情：`2023-02-01` 至 `2026-11-20`，924 个交易日，`tushare` 标准模式。
- 登录：使用用户提供的、仅由验收脚本以 `httpx` 客户端加载的本地 Cookie 文件；未输出、复制或记录 Cookie/密钥。
- 未修改 AI 配置、管理员账号/密码、既有策略或既有预设；未重启、未部署、未启动仿真/实盘。

## 用户会话与因子文件

| 会话 ID | 因子 ID | 因子源码哈希 |
| --- | --- | --- |
| `adb6b550dff94a31` | `accept_5496ac69_ma20dev` | `c9075f5b52782cdb` |
| `e5f9d2ee708b474e` | `accept_5496ac69_volatility10` | `8a45d3c2402e5825` |
| `206bfd0a1a044103` | `accept_5496ac69_volratio` | `545d91ba1d5d60f4` |

三个会话均由真实模型生成因子并落盘，但 AI 自动修复 3 轮后均停在
`plugin.future_invariance` 的 `插件计算超过内存预算` 诊断（会话状态 `failed`）。
未重新创建会话，也未改写因子源码；后续 PASS、IC、预设与回测均基于上述最终源码。

## 公式核验

对三份落盘源码在独立合成面板（含零收盘价、零成交量、跨证券、预热区）上执行，
并与直接 Polars 表达式逐值比较：

- `accept_5496ac69_ma20dev`：`close / MA20(close) - 1`；前 19 根为 null；MA20 为 0 时为 null；最大绝对误差 `0.0`。
- `accept_5496ac69_volatility10`：`std(close/prev_close-1, 10, ddof=1)`；前 10 根为 null；前收为 0 时为 null；最大绝对误差 `0.0`。
- `accept_5496ac69_volratio`：`MA5(volume) / MA20(volume) - 1`；前 19 根为 null；MA20(volume) 为 0 时为 null；最大绝对误差 `5.9e-08`（源码内 `Float32` 转换）。
- 三者均无 NaN/Inf，输出按 `(asset, date)` 对齐。

## 风洞（与回测同窗口）

命令：`millionaire factor check <factor_id> --start 2025-11-21 --end 2026-11-20 --json`
（部署版默认 512 MB 插件预算不足，运行进程临时设置 `QUANTIDE_FACTOR_PLUGIN_MEMORY_MB`；未改配置文件）。

| 因子 | 风洞 run_id | 结果 | 检查项 |
| --- | --- | --- | --- |
| `accept_5496ac69_ma20dev` | `a504a59ca93649f39712e9acfdcd8bc1` | PASS | contract / cross_section_isolation / deterministic / future_invariance 均 PASS；golden_cases N/A |
| `accept_5496ac69_volatility10` | `2426034d44694503be05c14ac0bc0505` | PASS | 同上 |
| `accept_5496ac69_volratio` | `37129a8c5b21490da8a24b96de96bf89` | PASS | 同上 |

三个记录的数据范围均为 `2025-11-21` 至 `2026-11-20`，`data_hash = ac0dcea8…`。
网页因子报告页当前显示 PASS，并分别包含上述 run_id。

## 因子研究（1 年，1/3/5 日持有期）

命令：`millionaire factor study <factor_id> --start 2025-11-21 --end 2026-11-20 --holdings 1,3,5 --price close --json`

| 因子 | study_id | Rank IC 均值（1/3/5 日） | 有效天数（1/3/5 日） |
| --- | --- | --- | --- |
| `accept_5496ac69_ma20dev` | `6f6645d21b50` | -0.0228 / -0.0294 / -0.0366 | 240 / 238 / 236 |
| `accept_5496ac69_volatility10` | `0a0fa3e60d97` | -0.0553 / -0.0672 / -0.0753 | 240 / 238 / 236 |
| `accept_5496ac69_volratio` | `92746fcddf5f` | -0.0323 / -0.0357 / -0.0360 | 240 / 238 / 236 |

三者均有有效 IC 样本；未要求显著性，负号仅表示方向。

## 共同预设

- preset_id：`accept_5496ac69_combo`
- 名称：验收三因子日线组合
- 策略：`MLMomentumReversalStrategy`，周期 `1d`，`label_kind=raw_return`
- features：`accept_5496ac69_ma20dev`、`accept_5496ac69_volatility10`、`accept_5496ac69_volratio`（仅此三项）
- preset_hash：`9ea8e6a02e5f8a82aee913d718a97b3ee82dae33cf6c977c206502cb701bf490`
- `millionaire preset list --json` 确认当前只有这一个预设，未覆盖既有预设。

## 回测

命令：`millionaire backtest run --strategy MLMomentumReversalStrategy --preset accept_5496ac69_combo --start 2025-11-21 --end 2026-11-20 --json`

- portfolio_id：`bfde36f5d776480894087d6fab0d363e`
- 初始资金：1,000,000；期末权益：350,404.87
- 配置：3 个 feature、`use_lightgbm=true`、`train_window=45`、`retrain_days=5`、`label_kind=raw_return`、`bar_interval=1d`
- 模型：`MLMomentumReversalStrategy-e645522b8efe/54b7c5a09ca6c8409cf2`，元数据 `engine=LightGBM`，产物为 `lightgbm.sklearn.LGBMRegressor`，`n_features=3`
- SHAP Top 特征恰好为三个验收因子（share 0.470 / 0.321 / 0.209）
- 成交：1,522 笔（买入 763、卖出 759），覆盖 495 只证券，首笔 `2025-11-21`，末笔 `2026-11-20`
- 结果：总收益 -64.96%，年化 -66.59%，最大回撤 -74.41%，Sharpe -2.20（结果不佳，但训练与成交真实发生）
- 审计绑定：三个 feature 的 `audit_evidence` 均为 `MATCHED`，分别绑定 `a504a59…`、`2426034…`、`37129a8…`

可访问地址（本机转发）：

- `http://127.0.0.1:8130/factors/accept_5496ac69_ma20dev?tab=report`
- `http://127.0.0.1:8130/factors/accept_5496ac69_volatility10?tab=report`
- `http://127.0.0.1:8130/factors/accept_5496ac69_volratio?tab=report`
- `http://127.0.0.1:8130/strategy/backtest/bfde36f5d776480894087d6fab0d363e`
- `http://127.0.0.1:8130/strategy/backtest/bfde36f5d776480894087d6fab0d363e?tab=trades`

## 发现的问题

1. **默认 512 MiB 插件内存预算不足以承载全市场面板**（已定位、已窄修并实测）
   - 部署版在风洞中把完整 13 列面板 pickle 给插件 worker；仅 1 年窗口、约 133 万行的面板就使 worker RSS 达到约 624 MB，超过 512 MB 预算，于是 `plugin.contract` /
     `plugin.cross_section_isolation` / `plugin.future_invariance` 直接报“插件计算超过内存预算”，AI 会话因此耗尽 3 轮修复。
   - 同一源码在 `QUANTIDE_FACTOR_PLUGIN_MEMORY_MB=1024/4096` 下全部 PASS。
   - 仅做“只发声明列”的投影并不够：在同一 1.25M 行合成面板上实测，512 MiB 下 cold 分支可过，但 warm 分支仍需把两张完整面板同时 pickle 进一个子进程，`volatility10` 557.6 MB、`volratio` 602.1 MB，审计仍失败。因此追加了第二处修复：审计 warm 分支改为把两个投影 payload 写入运行期 IPC 临时文件，worker 逐帧读取并在两帧之间释放。
   - 修复后在同一环境下 warm 峰值降到 328/443/457 MB，三个因子的 cold + warm 全部在默认 512 MiB 内通过。
2. **资源型失败被误当成因子缺陷**：原实现把内存/超时失败与公式错误混在一起，AI 会反复重写本来正确的因子代码。现已新增 `PluginBudgetError` 与审计 `resource_budget` 分类，自动修复循环遇到预算失败会停止并说明是执行/数据预算问题，不消耗修复轮次。
3. **中断的首次回测留下空 portfolio**：`3b2c37474c19414294e6617b81848ec5`
   有一次 CLI 调用被本地工具中断，留下了审计绑定和空 portfolio（0 笔成交）；最终验收使用完整完成的 `bfde36f5…`。未删除该空记录。
4. **IC 研究（`run_factor_ic_study`）在 150 s 预算内超时，根因是证券池趟过滤的二次复杂度**（已定
   位、已窄修并实测）
   - CLI 研究约 32 分钟，几乎全部耗在 `attach_universe_eligibility` → `filter_universe_for_date`
     → `_listing_mask`。原实现对每个交易日、每只股票各调用一次
     `calendar.get_trade_dates(list_date, trade_date)`，而该调用用 pyarrow compute
     `greater_equal + less_equal + equal` 对整个日历表做全表过滤，于是单日约 5.8–6.1 s，
     336 个交易日累计约 33 分钟；`filter_universe_for_date` 其余部分单日仅 0.03–0.07 s。
     即问题出在“上市天数”，不是 IC 聚合。
   - 修复：`quantide/factors/universe.py` 新增 `_listing_day_counts`，每个交易日只扫描一次日历
     （`[最早 list_date, trade_date]`），再用 `bisect_left` 二分计数；PIT 语义不变（未来
     `list_date` 仍按“未知”处理并计入 `list_missing` 告警）。
   - 实测：单日 `_listing_mask` 由约 5.8 s 降到约 0.01 s；剔除数量逐值一致
     （`listing_rows` 5 443 / 5 443 / 5 536、`counts` 一致）。真实入口
     `run_factor_ic_study(factor_id, lookback="1y")` 在隔离环境、默认 150 s 预算下用 **64.7 s**
     完成，输出 1/3/5 日 RankIC、十分位与 universe 汇总（`dates=337`、
     `effective_rows=1 772 084`、`initial=1 847 162`、`st=63 464`、`listing_days=11 614`）。
     同一入口只跳过 universe 时 44.4 s，其中 `study_horizon`（IC 聚合）41.9 s，说明剩余的
     主要成本已是 IC 本身，不再超预算。
   - 该测量用了一个 PASS 徽章旁路：隔离 profile 里没有当前版本的风洞记录，而生成一条真实记录
     需要重跑被测量的审计，因此只把 `_require_pass` 换成直通；子进程、`run_custom_study`、
     标签与 IC 聚合均为发布代码。
5. **IC 未完成时页面只有红色 `failed` 徽章**（已补文案）：`quantide/web/pages/factors_studio.py`
   的 `_ic_table` 在 `results` 为空时返回 `None`，卡片只剩徽章，用户看不出“IC 研究没跑出来”。
   现在同一位置显示“IC 与十分位研究尚未完成，暂无可展示的 IC 数值。”，若工坊返回了原因
   （如超时文案）则追加“原因：…”。
6. **IC 研究在默认 512 MiB 下报 `KeyError: panel missing factor`**（已窄修并实测）
   - 上市天数修复后，`ma20dev`、`volatility10` 各约 65 s 完成；`volratio` 仍失败，
     24 s 返回 `worker_failed` / `KeyError: 'panel missing factor: accept_5496ac69_volratio'`。
   - 徽章不是原因：同一隔离环境里 `volratio` 的真实 2.1.0 风洞记录为 PASS，且
     `recorded_source_hash == current_source_hash`。失败发生在 `_load_study_panel` 里的插件计算。
   - 直接跑 `strict=True` 会抛 `PluginBudgetError`（… 1 139 048 448 > 536 870 912）；release
     代码把插件失败降级成 warning 后跳过该列，于是 IC 阶段只看到缺列。预算诊断被吞掉，
     用户看到的是“因子缺失”这种误导性错误。
   - 测量否定了“派生列导致超限”的假设：研究路径送给 worker 的 payload 本来就窄
     （`ma20dev` / `volatility10` 3 列 36.9 MB，`volratio` 7 列 93.1 MB），超预算来自
     **pickle 序列化峰值**。同一窄帧对照（默认 512 MiB）：裸子进程通过；`compute_once`
     的 pickle 路径 `memory`（570 163 200 > 536 870 912，0.3 s）；`compute_streamed` 的
     IPC 单帧读取通过（0.36 s，IPC 文件 110.5 MB）。
   - 修复（不改预算、不按日期分片、不改插件源码）：研究面板只计算目标因子
     （`_load_study_panel` → `load_factor_panel(..., feature_cols=[factor_id], strict_plugins=True)`）；
     单帧插件输入超过阈值时改走 IPC（复用 `spool_payloads` / `compute_streamed`）；
     目标因子撞预算时 `_study_worker` 返回结构化 `resource_budget`，由 `_run_process`
     重新抛出为 `AIToolError(resource_budget)`，不再退化成 `KeyError`。
   - 实测（隔离环境、真实 2.1.0 徽章门禁、默认预算）：`volratio` **63.8–64.1 s** 完成，
     `study_id=a371ab3988f8` / `772784492dc0`，241/239/237 天，RankIC
     −0.0292 / −0.0353 / −0.0361；两次运行的 IC 逐位一致。
   - 回归对照：`ma20dev` 64.3 s，RankIC −0.0252 / −0.0250 / −0.0337（241/239/237）；
     `volatility10` 64.5 s，RankIC −0.0457 / −0.0660 / −0.0704（241/239/237）。窄面板后
     与修复前数值逐位相同，说明只算目标因子没有改变结果。
   - 同一预设三因子 LightGBM 回测（隔离环境重跑，preset_hash 与上面相同）：
     `portfolio_id=c5725d6a374d47949c65da97c86562ae`，`engine` 为 LightGBM，1,522 笔成交，
     SHAP Top 恰好是三个验收因子（share 0.470 / 0.321 / 0.209），总收益 −64.96%、年化 −66.59%、
     最大回撤 −74.41%、Sharpe −2.20 —— 与首次回测同数，结果可复现。

## 默认 512 MiB 实测（修复后）

### 输入契约变更

- `worker_input_frame` 同时服务正式执行与审计 cold/warm：hfq 恰好应用一次；hfq 模式下 `adjust` 被消费且不允许再声明，raw 模式保留 `adjust`；只发送键列与插件声明的列，未声明的派生列自然被丢弃（插件需要额外输入必须写进 `required_columns`，缺列时报错会给出提示）。
- 插件读取未声明的列时，`compute_plugin` 返回指向 `required_columns` 的契约错误，而不是让旧插件静默读到缺失列。
- 审计 warm 分支不再把两张完整面板一起 pickle；payload 以 IPC 文件逐帧流式读取。

### 真实面板（mini-two，生产数据只读副本）

- 以下结果来自隔离临时 checkout（`/tmp/millionaire-budget-check/src`，通过 `PYTHONPATH` 覆盖），**正式部署版本未更新、未重启**。
- 解释器 3.13.11，polars 1.44.2；`QUANTIDE_FACTOR_PLUGIN_MEMORY_MB` 未设置，`_plugin_budget()` 实测 `512 MiB / 15 s`。
- 隔离 `QUANTIDE_CONFIG_HOME`；行情为 `~/.quantide/data` 的临时副本（未读写生产目录），窗口 `2025-11-21` 至 `2026-11-20`。
- 面板：1,332,302 行 × 13 列，5,607 只证券，截断点 `2026-02-25 / 2026-05-27 / 2026-08-20`。

| 因子 | 结果 | worker 峰值 RSS | 分支 |
| --- | --- | --- | --- |
| `accept_5496ac69_ma20dev` | PASS | 352.0 MB | cold + warm |
| `accept_5496ac69_volatility10` | PASS | 431.0 MB | cold + warm |
| `accept_5496ac69_volratio` | PASS | 445.6 MB | cold + warm |

`plugin.golden_cases` 仍为 `NOT_APPLICABLE`（插件未提供 GOLDEN_CASES），因此不能表述为“五项检查全部通过”。

### 合成规模面板（5,000 只证券，默认 512 MiB）

| 面板 | 行数 | cold（ma20dev / volatility10 / volratio） | warm（流式） | 三因子顺序执行 |
| --- | --- | --- | --- | --- |
| 1 年（250 日） | 1,250,000 | 286.0 / 365.7 / 412.0 MB，全部通过 | 327.8 / 443.4 / 457.0 MB，全部通过 | 484.4 MB，通过 |
| 3 年（750 日） | 3,750,000 | 560–627 MB；只有 ma20dev 偶尔在采样间隙“通过” | 567–722 MB，多数失败 | 635.8 MB，失败 |

### 边界与限制

- 默认 512 MiB 覆盖约 1 年、5,000+ 只证券（约 1.3M 行）的全市场面板；约 3 年（3.75M 行）窗口仍会超出默认预算，需要显式提高 `QUANTIDE_FACTOR_PLUGIN_MEMORY_MB`。
- `volratio` 声明了 5 个 OHLCV 列但实际只用 `volume`；声明越宽，投影后的 payload 越大。默认预算的余量取决于插件声明的列数，而不是公式本身。
- 预算是父进程每 50 ms 采样 RSS 强制执行的；`ru_maxrss` 自报峰值可能略高于阈值而未被采样命中（例如三因子同帧 cold 自报 539.9 MB 仍返回成功，3 年面板部分单因子运行也会在 560–611 MB 时偶然通过）。这是采样粒度的既有限制，不应当作可用余量；3 年面板应按超预算处理。

## 验证命令

- `pytest tests/unit/quantide/factors tests/unit/quantide/audit tests/unit/quantide/service/test_v05_ai_agent.py tests/unit/quantide/service/test_ai_budget_contract.py tests/unit/quantide/service/test_factor_wind_tunnel.py tests/unit/quantide/service/test_factor_audit_badge.py`：204 passed
- `pytest tests/unit/quantide/service tests/unit/quantide/web/test_ai_pages.py`：1268 passed
- `pytest tests/quality`：42 passed
- `ruff check` / `ruff format --check`（改动文件）：通过
- `mypy quantide/factors/plugins.py quantide/factors/plugin_worker.py quantide/audit/plugin_factor.py quantide/audit/runner.py quantide/service/ai_factor_tools.py quantide/service/ai_agent.py quantide/service/factor_study.py quantide/factors/alphatest.py`：通过
- `python -m scripts.artifact_paths --check-layout`：通过
- `pytest tests/unit/quantide/strategies/test_v05_pit_and_labels.py tests/unit/quantide/factors/test_factor_research.py tests/unit/quantide/service/test_factor_study.py tests/unit/quantide/service/test_factor_study_tasks.py tests/unit/quantide/service/test_tracking_universe_contract.py tests/unit/quantide/web/pages/test_ai_study_card.py`：通过（含新增的上市天数回归测试）
- `pytest tests/unit/quantide/web/pages`：通过（含新增 2 条 IC 缺失文案测试）
- `pytest tests/unit/quantide/web tests/unit/quantide/service tests/unit/quantide/factors tests/unit/quantide/strategies`：4 017 passed / 2 skipped，1 failed
  - 唯一失败 `test_ml_momentum_reversal.py::test_panel_cache_key_tracks_selected_factor_versions` 是既有测试隔离问题：同一进程内先跑 `test_fr_020_discovery_unit.py` 会用 `importlib.reload` 重载 `_ml_support`，后置的 `monkeypatch` 补丁打在被重载掉的函数上。单独跑两组均通过；把本次改动 stash 掉后同样失败，与本次修复无关。
- `pytest tests/unit/quantide/service/test_study_narrow_panel.py`：5 passed（只算目标因子、内置因子不碰插件、预算失败保留 `resource`、worker 结构化预算拒绝、`__tool_error__` 在工具边界重新抛出）
- `pytest tests/unit/quantide/factors tests/unit/quantide/service`：1334 passed

测量工件（临时目录，不进入版本库）：

- 合成面板与审计测量脚本：`/private/var/folders/yp/322pjbn96ns4sjrtjcqz27v00000gn/T/opencode/millionaire-e2e-eef77e4e/budget_probe/`
- IC 阶段剖析与真实入口测量：同目录上级 `study_probe/`（`profile_study.py`、`universe_probe.py`、`tool_ic_stage.py`、`tool_gate.py`、`seed_badges.py` 等）
- mini-two 真实面板结果：同目录 `real_audit_mini_two.json`；远端临时 worktree `/tmp/millionaire-budget-check/` 用完后已删除，IC 测量用的隔离环境 `/tmp/millionaire-study-check/` 只读生产数据的副本（未写入 `~/.quantide`、未读写 `auth.json`）。

未运行完整 `pytest tests`；未提交、未部署。
